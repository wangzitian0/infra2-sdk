"""Architecture and public-API contract guards for `infra2_sdk` (10 MECE modules)."""

from __future__ import annotations

import ast
import importlib
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable
from pathlib import Path

import pytest
import yaml
from fastapi import FastAPI

from infra2_sdk import _core

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "infra2_sdk"

EXPECTED_MODULES = (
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
EXPECTED_PRIVATE_MODULES = {
    "_core",
    "_llm_replay",
    "_runner",
    "_schema_gate",
    "_telemetry_runtime",
    "_testkit_check",
    "_testkit_pytest",
}


EXPECTED_EXPORTS: dict[str, tuple[str, ...]] = {
    "config": (
        "EnvironmentManifest",
        "EnvironmentTier",
        "RuntimeEnvKey",
        "assert_env",
        "resolve_tier",
    ),
    "telemetry": (
        "Telemetry",
        "bind_log_context",
        "current_request_id",
        "redact",
    ),
    "analytics": (
        "flush_analytics",
        "track_event",
    ),
    "http": (
        "KeyedRateLimiter",
        "RateLimitWindow",
        "create_async_http_client",
        "create_http_client",
        "request_with_retry",
    ),
    "service": (
        "CheckDetail",
        "HealthResponse",
        "HealthVerdict",
        "ProbeResult",
        "init_service",
        "serve",
        "sse_response",
    ),
    "storage": (
        "Postgres",
        "Redis",
        "S3",
        "S3NotFoundError",
        "S3UnavailableError",
        "unavailable_store",
    ),
    "auth": (
        "Auth",
        "AuthUser",
    ),
    "llm": (
        "DecodingSpec",
        "LlmReplayServer",
        "LlmSettings",
        "create_llm_agent",
        "stream_text",
    ),
    "jobs": (
        "JobSchedule",
        "Jobs",
    ),
    "notify": ("Notify",),
    "delivery": (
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
    ),
    "testkit": (
        "standin_env",
        "test_database",
    ),
}


ALLOWED_INTERNAL_IMPORTS: dict[str, set[str]] = {
    "_core": set(),
    "_llm_replay": {"_core"},
    "_runner": {"_core"},
    "_schema_gate": {"_core"},
    "_telemetry_runtime": {"_core"},
    "_testkit_check": {"analytics", "llm", "notify", "storage", "telemetry"},
    "_testkit_pytest": {"testkit"},
    "config": {"_core"},
    "telemetry": {"_core", "_telemetry_runtime", "config"},
    "analytics": {"_core"},
    "http": {"_core", "telemetry"},
    "service": {"_core", "_telemetry_runtime", "analytics", "config", "storage", "telemetry"},
    "storage": {"_core"},
    "auth": {"_core", "http", "storage"},
    "llm": {"_core", "_llm_replay", "telemetry"},
    "jobs": {"_core", "telemetry"},
    "notify": {"_core"},
    "delivery": {"_core", "_runner", "_schema_gate", "config"},
    "testkit": {"_llm_replay"},
}

EXPECTED_EXTRAS = frozenset(
    {
        "telemetry",
        "http",
        "fastapi",
        "postgres",
        "redis",
        "s3",
        "auth",
        "llm",
        "jobs",
        "notify",
        "all",
    }
)


def test_package_layout_version_and_exports() -> None:
    """`pyproject.toml` is the one source of the version; `EXPECTED_EXPORTS` is the surface."""
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    pkg = importlib.import_module("infra2_sdk")
    assert pkg.__version__ == pyproject["project"]["version"]
    assert pkg.__all__ == EXPECTED_MODULES

    py_stems = {
        p.stem for p in SRC_PKG.glob("*.py") if p.name not in {"__init__.py", "__main__.py"}
    }
    assert py_stems == set(EXPECTED_MODULES) | EXPECTED_PRIVATE_MODULES

    for mod_name in EXPECTED_MODULES:
        assert (ROOT / "tests" / f"test_{mod_name}.py").is_file(), (
            f"missing 1:1 test module tests/test_{mod_name}.py"
        )
        mod = importlib.import_module(f"infra2_sdk.{mod_name}")
        expected = EXPECTED_EXPORTS[mod_name]
        assert mod.__all__ == expected
        assert sorted(mod.__all__) == sorted(set(expected))
        assert dir(mod) == sorted(expected)
        for name in expected:
            assert hasattr(mod, name)


def test_public_functions_have_no_private_parameters() -> None:
    """No exported function or public method in public modules may leak _-prefixed parameters."""
    import inspect

    for mod_name, exports in EXPECTED_EXPORTS.items():
        mod = importlib.import_module(f"infra2_sdk.{mod_name}")
        for sym in exports:
            obj = getattr(mod, sym)
            targets = [obj] if inspect.isfunction(obj) else []
            if inspect.isclass(obj):
                targets = [
                    member
                    for mname, member in inspect.getmembers(obj, predicate=inspect.isfunction)
                    if not mname.startswith("_")
                ]
            for fn in targets:
                bad = [p for p in inspect.signature(fn).parameters if p.startswith("_")]
                assert not bad, f"{mod_name}.{sym} leaks private parameter(s): {bad}"


def test_runtime_env_key_matches_shared_env_yaml() -> None:
    from infra2_sdk import config

    groups = _core.shared_env_contract()["groups"]
    yaml_keys = [str(entry["name"]) for entries in groups.values() for entry in entries]
    assert yaml_keys, "shared_env.yaml declares no key"
    assert [(k.name, k.value) for k in config.RuntimeEnvKey] == [(k, k) for k in yaml_keys]
    shared = _core.shared_env_map()
    assert set(shared) == set(yaml_keys)
    with pytest.raises(TypeError):
        shared["DATABASE_URL"] = {}  # type: ignore[index]
    assert not hasattr(config, "SHARED_ENV"), "the shared table is private (#324 Slice 7)"


def test_strict_dag_internal_imports_ast() -> None:
    """Enforce zero lateral or reverse internal imports across all modules."""
    for mod_name, allowed in ALLOWED_INTERNAL_IMPORTS.items():
        path = SRC_PKG / f"{mod_name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("infra2_sdk."):
                        found.add(alias.name.split(".", 2)[1])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 1:
                    if node.module:
                        found.add(node.module.split(".", 1)[0])
                    else:
                        found.update(alias.name for alias in node.names)
                elif node.level == 0 and node.module and node.module.startswith("infra2_sdk."):
                    found.add(node.module.split(".", 2)[1])
        disallowed = found - allowed - {mod_name}
        assert not disallowed, (
            f"{mod_name}.py has disallowed internal imports: {sorted(disallowed)}"
        )


def test_zero_import_time_io_and_lazy_metadata() -> None:
    """Importing `infra2_sdk` and all public modules must not read YAML/metadata at import."""
    code = (
        "import sys, infra2_sdk\n"
        "for name in infra2_sdk.__all__:\n"
        "    __import__(f'infra2_sdk.{name}')\n"
        "from infra2_sdk import _core, delivery\n"
        "assert 'yaml' not in sys.modules, 'pyyaml loaded on import'\n"
        "assert _core.shared_env_contract.cache_info().currsize == 0\n"
        "assert _core.shared_env_map.cache_info().currsize == 0\n"
        "assert _core.default_user_agent.cache_info().currsize == 0\n"
        "assert delivery._load_stages_cached.cache_info().currsize == 0\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_optional_extras_dev_and_ci_smoke_parity() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    opt = pyproject["project"]["optional-dependencies"]
    assert set(opt) == EXPECTED_EXTRAS

    non_all = sorted({dep for extra, deps in opt.items() if extra != "all" for dep in deps})
    assert sorted(opt["all"]) == non_all

    groups = pyproject["dependency-groups"]

    def _expand(name: str) -> set[str]:
        """The requirements of a group, with each `include-group` read too (PEP 735)."""
        out: set[str] = set()
        for item in groups[name]:
            out |= _expand(item["include-group"]) if isinstance(item, dict) else {item}
        return out

    dev_deps = _expand("dev")
    assert set(opt["all"]) <= dev_deps
    # The Canary group is not a dependency of the wheel, but the tests import it.
    assert _expand("canary") <= dev_deps

    def _names(requirements: Iterable[str]) -> set[str]:
        return {re.split(r"[\s<>=!~;\[(]", req, maxsplit=1)[0].lower() for req in requirements}

    wheel = list(pyproject["project"]["dependencies"]) + [
        req for deps in opt.values() for req in deps
    ]
    assert not _names(_expand("canary")) & _names(wheel)

    ci_text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    match = re.search(r"for\s+extra\s+in\s+([^;]+);", ci_text)
    assert match is not None, "extras-smoke loop missing from .github/workflows/ci.yml"
    ci_extras = set(match.group(1).split())
    assert ci_extras == ({"core"} | EXPECTED_EXTRAS)


def test_readme_and_module_documents_match_the_code() -> None:
    """README: the extras and a link to each module document; the starter pins this version,
    in its wheel URL and in the tag of its App template, and testkit.yaml in the tag of its image.
    Each module document: each public name of its module."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    wheel_url = f"/releases/download/v{version}/infra2_sdk-{version}-py3-none-any.whl"
    assert wheel_url in (ROOT / "starter" / "pyproject.toml").read_text(encoding="utf-8")
    template = f"/infra2-testkit-app:v{version}\n"
    assert template in (ROOT / "starter" / "compose.yaml").read_text(encoding="utf-8")
    starter_ci = (ROOT / "starter" / "ci.yml").read_text(encoding="utf-8")
    for workflow in ("app-images-verify.yml", "app-images-publish.yml", "app-release-tag.yml"):
        assert f"wangzitian0/infra2-sdk/.github/workflows/{workflow}@v{version}" in starter_ci
    image = f"${{TESTKIT_IMAGE:-ghcr.io/wangzitian0/infra2-testkit:v{version}}}"
    testkit = (ROOT / "src/infra2_sdk/data/testkit.yaml").read_text(encoding="utf-8")
    services = yaml.safe_load(testkit)["services"]
    for name in ("otlp-signals", "openpanel", "llm", "mail"):
        assert services[name]["image"] == image, name
    devenv_image = f"${{TESTKIT_DEVENV_IMAGE:-ghcr.io/wangzitian0/infra2-devenv:v{version}}}"
    assert devenv_image in (ROOT / "starter" / ".devcontainer" / "compose.yaml").read_text(
        encoding="utf-8"
    )
    assert devenv_image in (ROOT / "canary" / "todo" / ".devcontainer" / "compose.yaml").read_text(
        encoding="utf-8"
    )
    assert "## Versions" in readme
    for extra in pyproject["project"]["optional-dependencies"]:
        assert f"| `{extra}` |" in readme, f"README.md misses the extra {extra}"
    for mod_name, exports in EXPECTED_EXPORTS.items():
        doc_path = f"docs/{mod_name}.md"
        assert f"]({doc_path})" in readme, f"README.md does not link {doc_path}"
        doc = (ROOT / doc_path).read_text(encoding="utf-8")
        for symbol in exports:
            # Inline code that starts with the whole name: `S3` or `S3.from_env()`, not `S3Client`.
            found = re.search(rf"`{re.escape(symbol)}(?![A-Za-z0-9_])[^`\n]*`", doc)
            assert found, f"{doc_path} misses the public name {symbol}"


def test_the_relative_links_of_the_documents_resolve() -> None:
    documents = [
        ROOT / "README.md",
        ROOT / "CONTRIBUTING.md",
        ROOT / "AGENTS.md",
        ROOT / "canary" / "todo" / "README.md",
        ROOT / "starter" / "README.md",
        *sorted((ROOT / "docs").glob("*.md")),
    ]
    for doc in documents:
        for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", doc.read_text(encoding="utf-8")):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            assert (doc.parent / target).exists(), f"{doc.relative_to(ROOT)} links {target}"


def test_fastapi_service_openapi_schema_and_routes(monkeypatch) -> None:
    from infra2_sdk.service import init_service

    monkeypatch.setenv("ENVIRONMENT", "local_dev")
    for key in list(os.environ):
        if key.startswith("OTEL_"):
            monkeypatch.delenv(key, raising=False)

    app = FastAPI()
    init_service(app, "guard-openapi-test", log_level=None)
    schema = app.openapi()
    paths = set(schema["paths"])
    assert "/health" in paths
    assert not {"/livez", "/readyz"} & paths

    components = schema["components"]["schemas"]
    assert {"CheckDetail", "HealthResponse"} <= set(components)
    check_props = components["CheckDetail"]["properties"]
    assert set(check_props) == {"ok", "duration_ms", "detail", "critical"}
    assert check_props["ok"]["type"] == "boolean"
    assert check_props["duration_ms"]["type"] == "number"
    assert check_props["critical"]["type"] == "boolean"


def test_functional_tests_use_public_surface_only() -> None:
    """Tests and Canary Todo code must not import SDK internals or call private helpers."""

    def _sdk_internal_violation(path: Path) -> list[str]:
        private_modules = {
            "infra2_sdk._core",
            "infra2_sdk._runner",
            "infra2_sdk._schema_gate",
            "infra2_sdk._telemetry_runtime",
            "infra2_sdk._testkit_pytest",
        }
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        findings: list[str] = []
        sdk_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name in private_modules:
                        findings.append(f"{path.name}:{node.lineno}: imports {alias.name}")
                    if alias.name == "infra2_sdk":
                        sdk_aliases.add(alias.asname or "infra2_sdk")
                    elif alias.name.startswith("infra2_sdk."):
                        sdk_aliases.add(alias.asname or alias.name.split(".")[-1])
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module in private_modules:
                    findings.append(f"{path.name}:{node.lineno}: imports from {node.module}")
                elif node.module == "infra2_sdk":
                    for alias in node.names:
                        if alias.name in EXPECTED_PRIVATE_MODULES:
                            findings.append(
                                f"{path.name}:{node.lineno}: imports infra2_sdk.{alias.name}"
                            )
                        sdk_aliases.add(alias.asname or alias.name)
                elif node.module.startswith("infra2_sdk."):
                    for alias in node.names:
                        if alias.name.startswith("_"):
                            findings.append(
                                f"{path.name}:{node.lineno}: "
                                f"imports private {node.module}.{alias.name}"
                            )
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr.startswith("_")
                and not node.attr.startswith("__")
            ):
                if isinstance(node.value, ast.Name) and node.value.id in sdk_aliases:
                    findings.append(
                        f"{path.name}:{node.lineno}: accesses {node.value.id}.{node.attr}"
                    )
                elif node.attr in {
                    "_poll_until_healthy",
                    "_main",
                    "_to_model_settings",
                    "_sensitive_env_names",
                    "_internal_client",
                    "_public_client",
                }:
                    findings.append(
                        f"{path.name}:{node.lineno}: accesses private attribute .{node.attr}"
                    )
        return findings

    targets = [
        p
        for p in sorted((ROOT / "tests").glob("*.py"))
        if p.name not in {"conftest.py", "test_architecture_guards.py"}
    ]
    targets.extend(sorted((ROOT / "canary" / "todo").rglob("*.py")))
    targets.extend(sorted((ROOT / "starter").rglob("*.py")))
    violations = [v for p in targets for v in _sdk_internal_violation(p)]
    assert not violations, "Private SDK access in black-box tests:\n" + "\n".join(violations)


# Public names that only infra2 uses: an App does not import them (`docs/delivery.md`).
INFRA2_ONLY_NAMES = {
    "delivery.STAGE_METADATA": "the infra2 runner reads the stage table",
    "delivery.Step": "infra2 gives the checks of a cell to run_checks",
    "delivery.StepResult": "infra2 reads the result of each check of a cell",
    "delivery.TRAIN_SLOT_CELLS": "the infra2 train maps a hook slot to its cells",
    "delivery.run_checks": "infra2 runs the checks of a cell after a deploy",
    "delivery.run_hook_process": "the infra2 runner runs the hook commands",
}


def _used_sdk_imports(source: str, *, filename: str = "<string>") -> set[str]:
    """Return canonical ``module.name`` SDK imports that are actually referenced in ``source``."""
    tree = ast.parse(source, filename=filename)
    used_names = {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load)
    }
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("infra2_sdk."):
            module = node.module.removeprefix("infra2_sdk.")
            for alias in node.names:
                local_name = alias.asname or alias.name
                if local_name in used_names:
                    imported.add(f"{module}.{alias.name}")
    return imported


def test_used_sdk_imports_ignores_unused_imports() -> None:
    sample = (
        "from infra2_sdk.http import KeyedRateLimiter  # noqa: F401\n"
        "from infra2_sdk.service import HealthVerdict as HV  # noqa: F401\n"
        "from infra2_sdk.storage import Postgres as Pg\n"
        "db = Pg.from_env()\n"
    )
    assert _used_sdk_imports(sample) == {"storage.Postgres"}


def test_every_public_name_has_a_todo_caller_or_an_infra2_only_reason() -> None:
    """P3: `canary/todo` imports and references each public name, except INFRA2_ONLY_NAMES."""
    imported: set[str] = set()
    # Top-level modules only: `canary/todo/tests` holds tests, not the App.
    for path in sorted((ROOT / "canary" / "todo").glob("*.py")):
        imported |= _used_sdk_imports(path.read_text(encoding="utf-8"), filename=str(path))
    public = {
        f"{module}.{name}"
        for module in EXPECTED_MODULES
        for name in importlib.import_module(f"infra2_sdk.{module}").__all__
    }
    rows = set(INFRA2_ONLY_NAMES)
    assert public - imported == rows, (
        "add a canary/todo caller, or an INFRA2_ONLY_NAMES row with its reason, for "
        f"{sorted(public - imported - rows)}; delete the rows that todo uses now or that "
        f"are no longer public: {sorted((rows & imported) | (rows - public))}"
    )


def test_runtime_env_key_matches_shared_env_yaml_and_port() -> None:
    from infra2_sdk import config

    assert "PORT" in _core.shared_env_map()
    assert config.RuntimeEnvKey.PORT.value == "PORT"

"""Invariant 3 (4.16.Z contract freeze guard) and Invariant 5 boundary tests."""

from __future__ import annotations

import importlib
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import infra2_sdk
from infra2_sdk.config import EnvironmentManifest
from infra2_sdk.delivery import CELL_POLICIES, CheckRow, RuntimeHooksManifest

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "tests" / "contract_freeze_baseline.json"
_SEMVER_RE = re.compile(r"\A(\d+)\.(\d+)\.(\d+)\Z")


def _parse_version(version: str) -> tuple[int, int, int]:
    match = _SEMVER_RE.fullmatch(version.strip())
    assert match is not None, f"unsupported version format: {version!r}"
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _live_contract() -> dict[str, list[str]]:
    public_names = sorted(
        f"{module}.{name}"
        for module in infra2_sdk.__all__
        for name in importlib.import_module(f"infra2_sdk.{module}").__all__
    )
    field_cls = (
        EnvironmentManifest.from_dict(
            {"source": "freeze-probe", "fields": [{"field": "f", "env": "F"}]}
        )
        .fields[0]
        .__class__
    )
    return {
        "public_surface_names": public_names,
        "environment_field_fields": sorted(field_cls.model_fields.keys()),
        "runtime_hooks_manifest_fields": sorted(RuntimeHooksManifest.model_fields.keys()),
        "check_row_fields": sorted(CheckRow.model_fields.keys()),
        "stages_cells": sorted(CELL_POLICIES.keys()),
    }


def _assert_contract_freeze(
    version: str,
    live: dict[str, list[str]],
    baseline: dict[str, list[str]],
) -> None:
    major, minor, patch = _parse_version(version)
    if (major, minor) == (4, 16) and patch >= 1:
        for surface, expected in baseline.items():
            actual = live.get(surface)
            assert actual == expected, (
                f"4.16.{patch} contract freeze violation on {surface}: "
                f"actual={actual!r}, expected={expected!r}"
            )


def test_contract_freeze_baseline_matches_live_contract() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"][
        "version"
    ]
    assert infra2_sdk.__version__ == version
    raw_baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    assert raw_baseline["version"] == version, (
        "release PR must update version in tests/contract_freeze_baseline.json"
    )
    baseline = {k: v for k, v in raw_baseline.items() if k != "version"}
    live = _live_contract()

    # Changelog parity check for unreleased public surface edits before freeze comparison.
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    unreleased = (
        changelog.split("## Unreleased", 1)[1].split("\n## ", 1)[0]
        if ("## Unreleased" in changelog)
        else ""
    )
    delta = sorted(set(raw_baseline["public_surface_names"]) ^ set(live["public_surface_names"]))
    missing = [n for n in delta if f"`{n}`" not in unreleased]
    assert not missing, f"name public surface edits under ## Unreleased in CHANGELOG.md: {missing}"

    assert len(live["stages_cells"]) == 10
    assert live == baseline
    _assert_contract_freeze(version, live, baseline)


def test_public_cli_modules_respond_to_help() -> None:
    for mod in infra2_sdk.__all__:
        res = subprocess.run(
            [sys.executable, "-m", f"infra2_sdk.{mod}", "--help"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 0, f"infra2_sdk.{mod} --help failed: {res.stderr[-300:]}"


@pytest.mark.parametrize(
    "surface",
    [
        "public_surface_names",
        "environment_field_fields",
        "runtime_hooks_manifest_fields",
        "check_row_fields",
        "stages_cells",
    ],
)
def test_simulated_4_16_1_mutation_fails_freeze_guard(surface: str) -> None:
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    baseline = {k: v for k, v in raw.items() if k != "version"}
    mutated = {k: list(v) for k, v in baseline.items()}
    mutated[surface] = [*mutated[surface], "synthetic_mutation"]
    with pytest.raises(AssertionError, match=surface):
        _assert_contract_freeze("4.16.1", mutated, baseline)


def test_4_17_0_does_not_fail_4_16_freeze_guard() -> None:
    raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    baseline = {k: v for k, v in raw.items() if k != "version"}
    mutated = {k: list(v) for k, v in baseline.items()}
    mutated["public_surface_names"] = [*mutated["public_surface_names"], "delivery.NewThing"]
    _assert_contract_freeze("4.17.0", mutated, baseline)


def test_invariant_5_no_ledger_or_github_builders_in_sdk() -> None:
    from infra2_sdk import delivery

    forbidden = (
        "StageRecord",
        "CheckVerdict",
        "OtlpLedgerBuilder",
        "LedgerBuilder",
        "GitHubClient",
    )
    for sym in forbidden:
        assert sym not in infra2_sdk.__all__
        assert sym not in delivery.__all__
        assert not hasattr(infra2_sdk, sym)
        assert not hasattr(delivery, sym)

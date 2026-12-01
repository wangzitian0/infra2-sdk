# Contributing

[README.md](README.md) defines the 7-module public contract; [`pyproject.toml`](pyproject.toml) defines the package version and core dependencies (`pydantic`, `pyyaml`, `opentelemetry-api`).

## Architecture Rules

- Keep public modules flat (`config`, `telemetry`, `http`, `service`, `storage`, `llm`, `delivery`) with `_core.py`, `_schema_gate.py`, and `_telemetry_runtime.py` as the internal helper modules.
- Keep module imports lazy with zero filesystem, network, or global OTel provider mutation.
- Prefix each module-internal helper and constant with `_`. `tests/test_architecture_guards.py` checks that each public name that a module binds at module level is in `__all__`. `__all__` and `__dir__` state the public surface, so an imported name can keep its plain name.
- Maintain 1:1 test modules (`tests/test_<module>.py`) without legacy shims or tombstone tests.

## Local Pre-Flight & Releasing

- **Local pre-flight** (`local.pre` in `src/infra2_sdk/data/stages.yaml`): run lint, format check, and focused unit tests for changed modules in one process (`uv run --no-sync ruff check . && uv run --no-sync ruff format --check . && uv run --no-sync pytest tests/test_<mod>.py -x`). The full Python 3.11–3.13 matrix, `extras-smoke`, and `canary-todo` container stack run in CI on PR push.
- **Version bumps**: default increments the **patch** number (`vX.Y.Z` -> `vX.Y.(Z+1)`), updating the active `vX-Y` Canary slot in-place. Increment minor (`vX.(Y+1).0`) only when intentionally provisioning a parallel Canary minor slot, and major (`v(X+1).0.0`) only on breaking contract cuts.
- **Release**: after PR merge and green `main` CI, bump `version` in `pyproject.toml`, update [CHANGELOG.md](CHANGELOG.md), [README.md](README.md), and [`docs/app-integration-contract.md`](docs/app-integration-contract.md) (`tests/test_architecture_guards.py` and `tests/wheel_smoke.py` read the version from `pyproject.toml`), run `uv lock`, merge to `main`, wait for `ci.yml` to pass on that merge commit SHA, then push tag `vX.Y.Z`. `.github/workflows/release.yml` publishes immutable GitHub Release artifacts and `ghcr.io/wangzitian0/infra2-canary-todo:vX.Y.Z`.

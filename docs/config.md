# `infra2_sdk.config`

An App declares its environment variables once, as a Pydantic model, checks them at start, and
keeps generated/handwritten manifests synchronized. No extra is needed.

**Not here:** reading a store or service (`storage`, `http`), OpenPanel analytics (`analytics`), log and OTLP setup (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `EnvironmentManifest` | Versioned manifest (`source`, `fields`, `contract_version=3`); `from_dict(..., strict=False)` / `from_file(..., strict=False)` ignore unknown legacy keys (`preview_exclude`), while `strict=True` rejects them |
| `assert_env(manifest, environ=None, *, tier=None, exclude_envs=())` | Validates the manifest, registers sensitive keys for redaction, and enforces `required` + `required_in` (fail-closed if an excluded env is unknown) |
| `RuntimeEnvKey` | Enum of the 39 canonical variables that the SDK reads (`DATABASE_URL`, `LLM_API_KEY`, ...) |
| `EnvironmentTier` | `local_dev`, `local_test`, `github_ci`, `preview`, `staging`, `production` |
| `resolve_tier(value)` | Canonicalizes a raw `ENVIRONMENT` string: `prod` → `production`, `dev` → `local_dev`, `canary` / `branch-x` → `preview` |

The 39 shared variables are declared in [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml) across 5 groups:
`runtime_identity` (9), `telemetry` (11), `analytics` (4), `storage` (9), and `llm` (6).

## Fail-closed startup validation (`assert_env`)

1. `manifest.validate_offline()` runs first (`RETIRED` names like `APP_ENV`, `IMAGE_TAG`, `SERVICE_NAME`, POSIX identifier checks, `shared_env.yaml` spelling & `sensitive=True` checks).
2. Sensitive variables are registered with `telemetry.redact()`. The registered values only
   grow: a later `assert_env` with another `environ`, or `Telemetry.init`, keeps the earlier ones.
3. Tier resolution when `tier is None`:
   - Non-blank `ENVIRONMENT` MUST resolve cleanly via `resolve_tier(raw, github_actions=...)`; an unknown string raises `ValueError` immediately.
   - Blank/unset `ENVIRONMENT` fails closed if any field declares `required_in`, and disallows `has_default=True` fallback for `required=True` fields.
   - Only `local_dev` and `local_test` permit absent `required=True, has_default=True` fields (without `required_in`) to fall back to code defaults.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.config export <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 written/unchanged; 1 on validation failure |
| `python -m infra2_sdk.config check <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 when file equals model (strict v3); 1 on drift/error |
| `python -m infra2_sdk.config assert <manifest_json> [--tier <tier>] [--deployed] [--exclude-env VAR]...` | 0 when `assert_env()` passes (`--deployed` clamps non-deployed/unset/invalid tiers to `production`); 1 otherwise |
| `python -m infra2_sdk.config check-manifest <manifest_json> [--against <other.json>...]` | 0 when `<manifest_json>` passes strict v3 schema + `validate_offline()` and shared `env` attributes match `--against` manifests; 1 otherwise |

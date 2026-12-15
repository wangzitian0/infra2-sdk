# `infra2_sdk.config`

An App declares its environment variables once, as a Pydantic model, and checks them at start.
No extra is needed.

**Not here:** reading a store or a service (`storage`, `http`), log and OTLP setup (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `EnvironmentManifest` | The versioned list of the variables of an App: `source`, `fields`, `contract_version` (3); `from_dict(..., strict=False)` / `from_file(..., strict=False)` ignore unknown extra fields unless `strict=True` |
| `EnvironmentField` | One variable: `field`, `env`, `required`, `required_in`, `has_default`, `sensitive`, `empty_ok`, `preview_exclude`, `group`, `description` |
| `assert_env(manifest, environ=None, *, tier=None)` | Checks the manifest and the environment at start (enforcing `required` and `required_in` for `tier` or `ENVIRONMENT`); see below |
| `RuntimeEnvKey` | The 39 variable names that the SDK reads (`DATABASE_URL`, `LLM_API_KEY`, ...) |
| `EnvironmentTier` | `local_dev`, `local_test`, `github_ci`, `preview`, `staging`, `production` |
| `resolve_tier(value)` | The tier of a raw `ENVIRONMENT` value: `prod` → `production`, `dev` → `local_dev`, `pr-12` → `preview` |

The 39 variables, each with its `group` and `sensitive` flag, are in [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml); `validate_offline()` and `assert_env` apply them. There are 4 groups:
`runtime_identity` (9), `telemetry` (15), `storage` (9) and `llm` (6).

## Make a manifest

`EnvironmentManifest.from_model(Settings, source="orders-api", overrides=None, include_shared_env=())` reads each field of a Pydantic model:

- The variable name is the `validation_alias` of the field (one string), else the `env_prefix` of
  the model plus the field name, in upper case. A field with 2 or more names (`AliasChoices`)
  raises `ValueError`.
- `required` comes from the model (or `json_schema_extra={"required": True}` when a field has a
  local code default, keeping `has_default=True`). `sensitive` comes from
  `json_schema_extra={"sensitive": True}` or a `SecretStr` type. `empty_ok`, `group` and
  `description` come from the field too.
- `overrides={"field": {...}}` changes the attributes of a field; an unknown field or attribute
  raises `ValueError`.
- `include_shared_env=("telemetry", ...)` opts into including non-sensitive (`sensitive: false`)
  shared keys from the named `shared_env.yaml` group(s) that are not already declared on the
  model (`required=False`, `has_default=True`, `empty_ok=True`). Sensitive shared keys are never
  injected. An unknown group name raises `ValueError`.

`manifest.fingerprint(environ)` gives a SHA-256 of the configured values, sorted by name.

## Check at start

`assert_env(manifest, environ=None, *, tier=None)` does three things, in this order:

1. It runs `manifest.validate_offline()` and raises `ValueError` on each problem: a name that is
   not an upper-case POSIX identifier; a retired variable name (`APP_ENV`, `IMAGE_TAG`,
   `SERVICE_NAME`); a shared name with another spelling or without
   `sensitive` when `shared_env.yaml` marks it sensitive; a sensitive variable with a default
   that is neither required nor `empty_ok`.
2. It registers each sensitive value, so that `telemetry.redact()` and the JSON logs hide it.
3. It checks required variables: when the effective tier (from `tier`, or `ENVIRONMENT` with
   `GITHUB_ACTIONS` via `resolve_tier` if non-empty and valid) is `local_dev` or `local_test`, a
   field with `required=True` and `has_default=True` may be absent from `environ` (using its code
   default). For deployed tiers (`preview`, `staging`, `production`, `github_ci`) or when the tier
   is unset/unrecognized, all `required=True` variables must be present and non-blank, else
   `ValueError` names them: `orders-api: missing 1 variable(s): DATABASE_URL`.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.config export <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 written or unchanged; 1 when `validate_offline()` fails |
| `python -m infra2_sdk.config check <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 when the file equals the model; 1 with a diff when it is stale or the manifest is invalid |
| `python -m infra2_sdk.config assert <manifest_json> [--tier <tier>] [--deployed]` | 0 when `assert_env()` passes (`--deployed` clamps unset, unrecognized, or non-deployed tiers to `production`); 1 with redacted error on missing/invalid variables |

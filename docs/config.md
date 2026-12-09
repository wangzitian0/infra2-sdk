# `infra2_sdk.config`

An App declares its environment variables once, as a Pydantic model, and checks them at start.
No extra is needed.

**Not here:** reading a store or a service (`storage`, `http`), log and OTLP setup (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `EnvironmentManifest` | The versioned list of the variables of an App: `source`, `fields`, `contract_version` (3) |
| `EnvironmentField` | One variable: `field`, `env`, `required`, `has_default`, `sensitive`, `empty_ok`, `group`, `description` |
| `assert_env(manifest, environ=None)` | Checks the manifest and the environment at start; see below |
| `RuntimeEnvKey` | The 39 variable names that the SDK reads (`DATABASE_URL`, `LLM_API_KEY`, ...) |
| `EnvironmentTier` | `local_dev`, `local_test`, `github_ci`, `preview`, `staging`, `production` |
| `resolve_tier(value)` | The tier of a raw `ENVIRONMENT` value: `prod` → `production`, `dev` → `local_dev`, `pr-12` → `preview` |

The 39 variables, each with its `group` and `sensitive` flag, are in [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml); `validate_offline()` and `assert_env` apply them. There are 4 groups:
`runtime_identity` (9), `telemetry` (15), `storage` (9) and `llm` (6).

## Make a manifest

`EnvironmentManifest.from_model(Settings, source="orders-api")` reads each field of a Pydantic model:

- The variable name is the `validation_alias` of the field (one string), else the `env_prefix` of
  the model plus the field name, in upper case. A field with 2 or more names (`AliasChoices`)
  raises `ValueError`.
- `required` comes from the model. `sensitive` comes from `json_schema_extra={"sensitive": True}`
  or a `SecretStr` type. `empty_ok`, `group` and `description` come from the field too.
- `overrides={"field": {...}}` changes the attributes of a field; an unknown field or attribute
  raises `ValueError`.

`manifest.fingerprint(environ)` gives a SHA-256 of the configured values, sorted by name.

## Check at start

`assert_env(manifest)` does three things, in this order:

1. It runs `manifest.validate_offline()` and raises `ValueError` on each problem: a name that is
   not an upper-case POSIX identifier; a retired variable name (`APP_ENV`, `IMAGE_TAG`,
   `SERVICE_NAME`); a shared name with another spelling or without
   `sensitive` when `shared_env.yaml` marks it sensitive; a sensitive variable with a default
   that is neither required nor `empty_ok`.
2. It registers each sensitive value, so that `telemetry.redact()` and the JSON logs hide it.
3. It raises `ValueError` that names each required variable that is missing or blank:
   `orders-api: missing 1 variable(s): DATABASE_URL`.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.config export <module:Settings> --json <path> [--source <label>]` | 0 written or unchanged; 1 when `validate_offline()` fails |
| `python -m infra2_sdk.config check <module:Settings> --json <path> [--source <label>]` | 0 when the file equals the model; 1 with a diff when it is stale or the manifest is invalid |

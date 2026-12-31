# `infra2_sdk.config`

An App declares its environment variables once, as a Pydantic model, checks them at start, and
keeps generated/handwritten manifests synchronized. No extra is needed.

**Not here:** reading a store or service (`storage`, `http`), OpenPanel analytics (`analytics`), log and OTLP setup (`telemetry`).

## Public names

| Name | What it gives |
|---|---|
| `EnvironmentManifest` | Versioned manifest (`source`, `fields`, `contract_version=3`); each field accepts an optional `source` (`platform`, `generated`, `service`, `external`) describing who supplies it; `from_dict` / `from_file` reject unknown keys (such as a misspelled key or a legacy `preview_exclude`) and unknown `source` values |
| `assert_env(manifest, environ=None, *, tier=None, exclude_envs=())` | Validates the manifest, registers every declared variable for redaction, and enforces `required` + `required_in` (fail-closed if an excluded env is unknown) |
| `RuntimeEnvKey` | Enum of the canonical variables that the SDK reads (`DATABASE_URL`, `LLM_API_KEY`, ...) |
| `EnvironmentTier` | `local_dev`, `local_test`, `sandbox`, `github_ci`, `preview`, `staging`, `production` |
| `resolve_tier(value)` | Canonicalizes a raw `ENVIRONMENT` string: `prod` → `production`, `dev` → `local_dev`, `branch-<slug>` / `branch_<slug>` → `preview` (rejects `canary`, `commit-*`, `tag-v*`, `preview/*`, `pr-*`) |

The shared variables are declared in [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml) across these groups:
`runtime_identity`, `telemetry`, `browser_telemetry`, `analytics`, `storage`, `llm`, `jobs`, `notify`, and `auth`.

## Fail-closed startup validation (`assert_env`)

1. `manifest.validate_offline()` runs first (POSIX identifier checks, `shared_env.yaml` spelling & `sensitive=True` checks).
2. Every declared variable is registered with `telemetry.redact()` (see
   [Redaction of declared values](#redaction-of-declared-values)). The registered values only
   grow: a later `assert_env` with another `environ`, or `Telemetry.init`, keeps the earlier ones.
3. Tier resolution when `tier is None`:
   - Non-blank `ENVIRONMENT` MUST resolve cleanly via `resolve_tier(raw, github_actions=...)`; an unknown string raises `ValueError` immediately.
   - Blank/unset `ENVIRONMENT` fails closed if any field declares `required_in`, and disallows `has_default=True` fallback for `required=True` fields.
   - Only `local_dev`, `local_test`, and `sandbox` permit absent `required=True, has_default=True` fields (without `required_in`) to fall back to code defaults.
4. For every `shared_env.yaml` group referenced by the manifest, `assert_env` enforces co-required variables (`requires` and value-conditional `requires_when`) whenever any variable in that group is set. An app with an optional group completely unset boots normally; `OPENPANEL_API_URL` alone is also permitted for informational liveness checks when analytics is off.

## Redaction of declared values

A log shows the key of a declared variable, not its value. There are two tiers:

| Tier | Which variables | Where the value is hidden |
|---|---|---|
| Secret | `sensitive`, or a name that looks like a secret (`*_SECRET`, `*_TOKEN`, `*_PASSWORD`, `*_KEY`, ...) | Log text, exception bodies, span attributes, metric attributes, and the analytics events |
| Config | Each other declared variable, and the form without credentials of any URL value that has them | Log text and exception bodies only |

- A hit by value prints `[REDACTED:<NAME>]`. A hit by pattern (a token prefix, a URL password, a
  `key=value` pair, a PEM private-key block, a random token) or by `extra_secrets` prints `[REDACTED]`.
- A random token is a run of 40 to 128 characters of `A-Z a-z 0-9 + /` (and `=` padding) with no
  neighbour in `A-Za-z0-9+/_.=-`, with an upper-case letter, a lower-case letter and a digit, at
  most two `/` (a path), and at least 4.5 bits of entropy for each character. A hex string never has
  4.5 bits (a commit, an image digest stay). An AWS secret access key is one, except after `=`
  (`NAME=<key>`): the rule is a heuristic, which hides about 96% of random 40-character values and
  also a base64 SHA-256 digest. It runs after the value passes, so a declared secret keeps its name.
  A private-key block runs from its `BEGIN` line to its `END` line, or to the end of the text.
- A config value is hidden as a whole token: no ASCII letter, digit or `_` touches it, and no
  `@` precedes it (the domain of an e-mail address is left to the e-mail pass, which hides the
  whole address). `partner.example.com` is hidden in `mail partner.example.com down` and in
  `api.partner.example.com`, and stays in `partner.example.company`. A longer value wins over a
  shorter one that it contains. A URL value is also hidden without its credentials (`DATABASE_URL`
  prints its key where the URL pass has removed the password).
- Two variables with the same value: a secret wins over a config value, then the name that sorts
  first is printed.
- **Not hidden:** a config value of fewer than 8 characters; a value that is one plain word or
  one number (`localhost`, `production`, `openrouter`, `123456789012`); a value that touches a
  letter or digit (`partner.example.company`); the values of the `runtime_identity`
  group (`shared_env.yaml`) and of `OTEL_SERVICE_NAME`, and a copy of one under another
  name; every config value in a span, a metric or an analytics event (a label that people
  search). Any other value is hidden wherever it stands as a token, also when it is common text
  (a region `us-east-1`, a type `application/json`): declare a variable for a secret or a
  deployment fact, not for a constant.
- `Telemetry.init(manifest=...)` and `init_service(manifest=...)` register the variables of
  their manifest in the same way.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.config export <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 written/unchanged; 1 on validation failure |
| `python -m infra2_sdk.config check <module:Settings> --json <path> [--source <label>] [--include-shared-env <group>...]` | 0 when file equals model (strict v3); 1 on drift/error |
| `python -m infra2_sdk.config assert <manifest_json> [--tier <tier>] [--deployed] [--exclude-env VAR]...` | 0 when `assert_env()` passes (`--deployed` clamps non-deployed/unset/invalid tiers to `production`); 1 otherwise |
| `python -m infra2_sdk.config check-manifest <manifest_json> [--against <other.json>...]` | 0 when `<manifest_json>` passes strict v3 schema + `validate_offline()` and shared `env` attributes match `--against` manifests; 1 otherwise |

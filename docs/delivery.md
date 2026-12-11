# `infra2_sdk.delivery`

An App declares its checks for each stage, runs them with one command in its own repository
(`run`), and checks its database schema before a deploy. infra2 runs the checks of the stages
after a deploy. No extra is needed; `check-schema` needs the `postgres` extra.

**Not here:** the deploy itself (infra2), the health route that the checks call (`service`), the configuration check at start (`config`).

## Public names

| Name | What it gives |
|---|---|
| `RuntimeHooksManifest` | The `runtime-hooks.manifest.json` of an App: `schema_version` (3), `service`, `artifacts_dir`, `required_env`, `optional_env`, `inherit`, `schema_check`, `checks`; `from_dict(..., strict=False)` / `from_file(..., strict=False)` ignore unknown extra fields unless `strict=True` |
| `CheckRow` | One check: `id`, `argv`, `needs`, `writes`, `accepts_scale`, `timeout_seconds`, `bootstrap`, `required_env`, `optional_env`, `checkout_lineage`, `cells` (explicit list or `{add, remove}`), `off`; `resolve_cells()` gives the cells where it runs |
| `CELL_POLICIES` | The 12 cells of `stages.yaml`, read only: `local.pre`, `ci.pre`, `preview.{pre,operation,post}`, `staging.{pre,operation,post}`, `prod.{pre,operation,post}`, and `scheduled_audit` |
| `CellPolicy` | One cell: `stage`, `phase`, `stage_id`, `owner`, `check_list`, `trigger`, `budget_seconds`, `scale`, `enforcement`, `stop_on_fail`, `capabilities` |
| `STAGE_METADATA` | `policy_version`, `bootstrap_cap_seconds` and `stages` of `stages.yaml`, read only. The infra2 runner reads it. An App does not import it. |
| `BOARD_METRICS` | **Deprecated in 4.15.16.** The numbers of the delivery board in `board.yaml`, read only, by id: the train level and the App level. Kept for backwards compatibility in `4.15.x`. An App does not import it. |
| `BoardMetric` | **Deprecated in 4.15.16.** One number: `level`, `unit`, `direction`, `goal`, `goal_source`, `window_days` or `window_runs`, `formula`; `meets(value)` compares a value with the goal. Kept for backwards compatibility in `4.15.x`. An App does not import it. |

A check with `writes=True` cannot run in `prod`: the manifest raises `ValueError`.
Checks can declare an explicit `cells: [...]` list (which validates ownership, `writes` in `prod`,
and cell capabilities directly without `needs` broadcasting) or legacy `{add, remove}` overrides.
Deprecated phantom cell names (`local.operation`, `local.post`, `ci.operation`, `ci.post`) are stripped from
`{add, remove}` overrides during migration.

## The delivery board (deprecated)

> **Deprecated:** `board.yaml` (`BOARD_METRICS` / `BoardMetric`) is deprecated as of `4.15.16`
> and retained for backwards compatibility in `4.15.x`; `infra2` owns delivery board metrics.

`board.yaml` defines each number of the delivery board; it computes nothing. infra2 computes each
number from the GitHub API and the stage records, and its watchdog sends the daily card and the
weekly digest. A `train` number has one value for the release train; an `app` number has one value
for each App on this SDK line. `goal_source` names the measured reason or the external criterion
of each goal. `goal` and `goal_source` are both `null` when nothing sets a goal yet: the board
reports the trend only, and `meets()` gives `None`. A value equal to the goal meets it; `meets()`
raises `ValueError` for a bool or a value that is not finite. The head of `board.yaml` defines the words of
the formulas (window, finished run, train, production promotion, train job, pin file, test file,
p90). The last word of an id names its unit
(`_hours`, `_minutes`, `_prs`, `_rate`, `_ratio`, `_share`). The goal of `pr_ci_p90_minutes` is the
budget of `ci.pre` in `stages.yaml`; a test checks it.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery run <cell> [--cwd .] [--manifest runtime-hooks.manifest.json] [--app-url <url>] [--version-ref local] [--json <path>]` | 0 each check passed; 1 a check failed, no check of the App is in the cell, or the cell is not one the App runs |
| `python -m infra2_sdk.delivery check-hooks <manifest.json> [--strict-train]` | 0 valid; 1 invalid (with `--strict-train`, requires all 7 train cells and `smoke`). It prints `{service, checks, inherited}`: the cells of each check, and the ids of the default checks |
| `python -m infra2_sdk.delivery doctor [--cwd .] [--env-manifest env.manifest.json] [--hooks-manifest runtime-hooks.manifest.json] [--json]` | 0 when env & hooks manifests, train slots, stage budgets, and script paths pass; 1 otherwise |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when the answer is HTTP 200 with `ok=true` or a healthy `status` (never `degraded` or `unhealthy`), and the version matches; 1 at the timeout |
| `python -m infra2_sdk.delivery surface [--url <url>] [--component name=url] [--expected-sha <sha>] [--expected-version <v>] [--sha-field <field>] [--check-mcp-unauth] [--timeout-seconds 80] [--interval-seconds 5] [--json]` | 0 when all health targets, version/SHA fields, and optional unauth MCP 401 checks pass; 1 otherwise |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--manifest <path> | --hooks-manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--json]` | 0 ok; 1 blocked; 3 not evaluated |

## `run`: the pipeline of an App

The default pipeline of an App is one command for each cell that the App owns:

| Where | Command |
|---|---|
| Git hook before a push | `python -m infra2_sdk.delivery run local.pre` (budget of `local.pre` in `stages.yaml`; stops at the first failure) |
| CI of each pull request | `python -m infra2_sdk.delivery run ci.pre` (budget of `ci.pre` in `stages.yaml`) |
| Against a running App, for example a local stack in CI | `python -m infra2_sdk.delivery run preview.post --app-url http://127.0.0.1:8000` |

What it does, in order:

1. The check of the SDK, `hooks`: the manifest is valid for this SDK version.
2. Each check of the manifest whose cells include the cell, in manifest order. A check that
   needs only `code` goes to the `local` and `ci` cells; one that needs `running_service`
   goes to the cells after a deploy, and `run` asks for `--app-url`.
3. The `bootstrap` commands of the checks run once each, in `bootstrap_cap_seconds` of `stages.yaml`.
   The budget of the cell then starts: the sum of the check timeouts, at most the budget of
   the cell. Each check gets its own timeout or the rest of the budget, whichever is shorter;
   a timeout kills the process group of the check (exit 124), and so does no output for `STALL_SECONDS` (`infra2_sdk._runner`).
4. A check gets `PATH`, `HOME`, `LANG`, `LC_ALL`, `TERM`, `TMPDIR`, `USER`, `VIRTUAL_ENV`,
   `UV_CACHE_DIR` and `PLAYWRIGHT_BROWSERS_PATH`, the `required_env` and `optional_env` of the
   manifest and the check, `PYTHONPATH=.`, `HOOK_CELL`, `HOOK_SLOT` (the cell),
   `HOOK_POLICY_VERSION`, `HOOK_ARTIFACTS_DIR`, `ENVIRONMENT` (the tier of the stage, never
   the value of the caller), `APP_VERSION_REF` (`--version-ref`) and `APP_URL`. A missing
   required variable fails the run. The output of a check is redacted, then cut to its end.
5. A check leaves no process: its process group goes when it ends. A check that does not run
   (an earlier failure with `stop_on_fail`, or the end of the budget) is in the result as
   `not run`. The manifest path is relative to `--cwd`.

A cell with no check of the App fails: a green result always checked the App. `run` refuses a
cell that the platform owns (`*.operation`, `preview.pre`, `staging.pre`, `prod.pre`).

`--json` writes `{cell, service, passed, budget_seconds, seconds, checks: [{id, passed,
exit_code, seconds, detail, stdout_tail, stderr_tail}]}`.

The SDK had a runner until 4.14.4 (`run-cell`), removed because no App called it. The Canary
Todo calls `run`; infra2 runs the stages after a deploy with its own copy.

## Default checks: `inherit`

One line in the manifest gives an App the default checks of the SDK: `"inherit": "sdk"`. A
manifest without the line holds only the checks that it writes.

| Id | Cells | What it runs | `timeout_seconds` |
|---|---|---|---|
| `smoke` | `preview.operation`, `staging.operation`, `prod.operation` | `poll --url $APP_URL/api/health --expected-version $APP_VERSION_REF --timeout-seconds 80 --interval-seconds 5` | 100 |
| `health` | `preview.post`, `staging.post`, `prod.post`, `scheduled_audit` | `poll --url $APP_URL/api/health --timeout-seconds 20 --interval-seconds 2` | 30 |

- The two checks fill the 7 cells that the release train needs (`check-hooks --strict-train`).
  `/api/health` is the route that infra2 reads. `smoke` waits until the App serves the release
  of the deploy. `health` reads the health only.
- Each check stops when `APP_URL` is not set. `smoke` also stops when `APP_VERSION_REF` is not
  set: it does not pass without a release.
- A poll prints only at its end. Each poll ends before the runner stops a check that prints
  nothing (`STALL_SECONDS`), so a failed check prints its reason.
- A check of the manifest with the id `smoke` or `health` replaces the default check of that id.
- Order: the default checks, then the checks of the manifest.
- The cells of the repository pipeline (`local.*`, `ci.*`) have no default check, and a cell
  with no check still fails.
- The SDK that reads the manifest gives the default checks: the SDK of the App for `run`,
  `check-hooks` and `doctor`, and the SDK of infra2 for the stages after a deploy. infra2 runs
  the command of a check in the hook environment of the App: the SDK of the lock of the App,
  or the Python of the runner when the App has no lock.
- An SDK release that does not know `inherit` refuses the manifest (`Extra inputs are not
  permitted`). It never runs the manifest with fewer checks.
- Order of an upgrade: first the SDK lock of infra2 holds a release with `inherit`, then an
  App writes the line or moves to a tag that has it. In the other order the hooks of the App
  fail at the read of the manifest.

## `check-schema`

It compares the table names, column names and enum labels of the code (`--metadata`, for
example SQLAlchemy metadata) with the database, and the Alembic heads when `--alembic-config`
is given. `--hooks-manifest` pulls defaults from `manifest.schema_check` (`metadata`, `imports`,
`alembic_config`, `ignore_tables`); explicit CLI flags override manifest defaults. It does not
compare column types.

- No `--metadata` and no `--alembic-config` (and no `--hooks-manifest` with `schema_check`):
  not evaluated (exit 3).
- Without `--alembic-config` the gate does not know if the release migrates: a table, column,
  enum type or enum label that the code does not know blocks with class `C`, and a missing
  enum type or label blocks.
- With a pending migration: the same unknown objects block with class `C`, and a new `NOT NULL`
  column on an existing table without `server_default` or `identity` also blocks with class `C`.
- With no pending migration: an unknown table or optional column is a report only; a missing
  column, a missing enum type or label, an unknown enum type or label, and an unknown column
  that needs a value block.
- An object that an extension owns never blocks. `--ignore-table` takes one table out of the
  comparison, on both sides.
- The JSON report states `checked`, `migrations_managed`, `migrations_pending` and
  `blocking_reason`.

The Canary Todo runs it with real SQLAlchemy metadata and Alembic in CI
([canary/todo/README.md](../canary/todo/README.md)).

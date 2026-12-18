# `infra2_sdk.delivery`

An App declares its checks for each stage, runs them with one command in its own repository
(`run`), and checks its database schema before a deploy. infra2 runs the checks of the stages
after a deploy. No extra is needed; `check-schema` needs the `postgres` extra when connecting to a live database.

**Not here:** the deploy itself (infra2), the health route that the checks call (`service`), the configuration check at start (`config`).

## Public names

| Name | What it gives |
|---|---|
| `RuntimeHooksManifest` | The `runtime-hooks.manifest.json` of an App: `schema_version` (3), `service`, `artifacts_dir`, `required_env`, `optional_env`, `inherit`, `schema_check`, `checks`; `from_dict` / `from_file` reject a retired cell or an unknown key (`write` for `writes`) and name it; `strict=False` strips them, only to read a manifest that another repository wrote with another SDK version |
| `CheckRow` | One check: `id`, `argv`, `needs`, `writes`, `accepts_scale`, `timeout_seconds`, `bootstrap`, `required_env`, `optional_env`, `checkout_lineage`, `cells` (explicit list or `{add, remove}`), `off`; `resolve_cells()` gives the cells where it runs |
| `CELL_POLICIES` | The 10 active cells of `stages.yaml`, read only: `local.pre`, `ci.pre`, `preview.post`, `staging.{pre,operation,post}`, `prod.{pre,operation,post}`, and `scheduled_audit` |
| `CellPolicy` | One cell: `stage`, `phase`, `stage_id`, `owner`, `check_list`, `trigger`, `budget_seconds`, `scale`, `enforcement`, `stop_on_fail`, `capabilities` |
| `STAGE_METADATA` | `policy_version`, `bootstrap_cap_seconds`, 5 linear `stages` (`0..4`), and `operational_flows` (`staging.provider_regression`) of `stages.yaml`, read only. The infra2 runner reads it. An App does not import it. |
| `TRAIN_SLOT_CELLS` | Each slot that the release train runs, with its cells, read only and derived from `stages.yaml`: the one-name `check_list` of each cell of a stage after `github_ci.merge_authority`, and of each flow. The infra2 train reads it. An App does not |
| `run_checks` | Runs the bootstrap entries of a cell, then each check, in order, inside the budget: `run_checks(steps, bootstrap=..., bootstrap_cap_seconds=..., budget_seconds=..., stop_on_fail=..., env=..., cwd=...)` returns the rows as a list of `StepResult`: one `bootstrap` row when a bootstrap entry ran, then one row for each check. A failed bootstrap gives that one row only. A bootstrap entry is a shell line or an argv. `stall_seconds` stops a process that prints nothing (default 90, 0 is off). Each value of `secrets`, and of each variable of `env` with a secret word in its name, is redacted from details and tails as the whole value: `[REDACTED:<NAME>]` for a variable, `[REDACTED]` for a value of `secrets` or for values that overlap or touch; a value under 4 characters is not a secret. `describe(stderr, stdout)` gives the detail of a process that exits non-zero or cannot start; it reads the redacted end of each output (at most 8,000 characters, from the start of a line), and its answer is redacted and cut to 8,000 characters at a line end (an answer with no line end there gives `exited with code N`). When `describe` raises, the detail is `exited with code N; describe raised <Error>` and the run goes on. `on_result(row)` gets each row when the runner has it. `delivery run` calls it, and so does infra2 after a deploy |
| `Step` | One check for `run_checks`: `id`, `argv`, `timeout_seconds` |
| `StepResult` | The result of one step: `id`, `passed`, `exit_code`, `seconds`, `detail`, `stdout_tail`, `stderr_tail`, `timeout_kind` (`overall` or `stall` when the runner stopped the process, else empty) and `ran`; `to_dict()`. A tail is the last 2000 characters of the redacted end of an output: the pattern rules read the raw text of at most its last 8000 characters, from the start of a line (and the whole line before when it is short, so that a key on it is read), then each value goes as its mark, with the rest of a value of at most 512 characters next to a rule's mark `[REDACTED…]`, what a rule left of it alone (the host and path of a URL value) and its form in a URL query; a window never starts inside a value. Still shown: a value printed in another form (JSON-escaped, another case), and the rest of a value that a rule's match ends inside when the value is longer than 512 characters or the mark next to it is not `[REDACTED…]` (the bare `REDACTED` of a URL query, `[EMAIL]`, a doubled `]`). An output whose last 8000 characters hold no line break before its last gives `[cut: no line break in the last 8000 characters]`. A check that the runner did not try to start, after a stop, has `ran` false, the exit code -1 and the detail `not run: ...`; a program that cannot start has `ran` true and the exit code 127 |
| `run_hook_process` | Executes one hook command in its own session (`start_new_session=True`), enforcing timeout/stall bounds and killing the process group on exit; returns `(exit_code, stdout, stderr, timeout_kind)`. An App does not import it. |

Checks can declare an explicit `cells: [...]` list (which validates ownership, `writes` in `prod`,
and cell capabilities directly) or `{add, remove}` overrides. Retired cell names
(`local.operation`, `local.post`, `ci.operation`, `ci.post`, `preview.pre`, `preview.operation`)
are rejected by every read (`delivery run`, `delivery doctor`, `check-hooks`, `check-schema
--manifest`, direct `CheckRow(...)`) and stripped only by an explicit `strict=False`, for a manifest
that another repository wrote with another SDK version.

## Commands

| Command | Exit |
|---|---|
| `python -m infra2_sdk.delivery run <cell> [--cwd .] [--manifest runtime-hooks.manifest.json] [--app-url <url>] [--version-ref local] [--json <path>]` | 0 each check passed; 1 a check failed, no check of the App is in the cell, or the cell is not one the App runs |
| `python -m infra2_sdk.delivery check-hooks <manifest.json> [--strict-train]` | 0 valid; 1 invalid (with `--strict-train`, requires a check in each cell of `TRAIN_SLOT_CELLS`) |
| `python -m infra2_sdk.delivery doctor [--cwd .] [--env-manifest env.manifest.json] [--hooks-manifest runtime-hooks.manifest.json] [--json]` | 0 when env & hooks manifests (strict), train slots, stage budgets, and script paths pass; 1 otherwise |
| `python -m infra2_sdk.delivery poll --url <url> [--expected-version <v>] [--expected-sha <hex>] [--expected-digest <digest>] [--timeout-seconds 60] [--interval-seconds 2]` | 0 when HTTP 200 with a healthy body (`status: degraded` does not pass) and all requested identity fields match (exact `==` version, hex-only SHA, digest); 1 at timeout |
| `python -m infra2_sdk.delivery surface [--url <url>] [--component name=url] [--expected-sha <hex>] [--expected-version <v>] [--expected-digest <digest>] [--expect-status METHOD:/path=CODE[,CODE2]] [--timeout-seconds 80] [--interval-seconds 5] [--json]` | 0 when all health targets, orthogonal 3-axis identity checks, and `--expect-status` assertions pass (`--url` defaults from `$APP_URL`; when `--url` is omitted, `--expected-version` defaults from `$APP_VERSION_REF` if non-empty and not `"local"` and `--expected-sha` defaults from `$APP_COMMIT_SHA`); 1 otherwise |
| `python -m infra2_sdk.delivery check-schema [--database-url <dsn>] [--manifest <path> \| --hooks-manifest <path>] [--metadata <module:ATTR>] [--import <module>] [--alembic-config <ini>] [--sql-migrations-dir <dir>] [--ignore-table <schema.table>] [--label <name>] [--timeout 15.0] [--json]` | 0 ok; 1 blocked; 3 not evaluated |

## `check-schema`

Compares SQLAlchemy `--metadata`, `--alembic-config` heads, and/or raw `--sql-migrations-dir`
`.sql` migrations against live PostgreSQL catalogs (`pg_class`, `pg_attribute`, `pg_enum`) — or
against changed `git diff` `.sql` files when `--sql-migrations-dir` runs offline without
`DATABASE_URL`. A `--sql-migrations-dir` that holds no `.sql` file checks nothing: without a
database the gate exits 3 (not evaluated), and with one `sql_migrations` is not in `checked`.

- Strips SQL comments (`--`, `/* ... */`), ignores `TEMP`/`TEMPORARY`/`pg_temp.*` tables, and
  parses `ADD COLUMN ... NOT NULL` alongside `DEFAULT`/`GENERATED`/`IDENTITY` in any clause order.
- Cross-checks `DROP TABLE [IF EXISTS]` and `ALTER TABLE ... DROP [COLUMN] [IF EXISTS]` against
  live DB catalogs: missing objects from an already-applied historical cleanup file return Class `A`,
  while dropping a live table/column or truncating a live table returns Class `C` (and `ALTER COLUMN TYPE`
  clears automatically once the live column already matches the target SQL type).
- Component targets (`--component name=https://.../version.json`) ending in `.json` are probed directly
  and accept pure version manifests containing expected identity fields (`version`, `git_sha`, `image_digest`)
  when no unhealthy indicator is present.

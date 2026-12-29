# Contributing

[README.md](README.md) tells an App how to use the SDK. This file is for a change to the SDK.

## Layout

- Ten public modules, one file each: `config`, `telemetry`, `analytics`, `http`, `service`,
  `storage`, `auth`, `llm`, `delivery`, `testkit`. Private modules: `_core`, `_llm_replay`, `_runner`, `_schema_gate`,
  `_telemetry_runtime`, `_testkit_check`, `_testkit_pytest`.
- The SDK has no deploy logic: Vault, Traefik, deploy Compose files and the release train stay
  in infra2. Test stand-ins are the same for each App, so they are here: `testkit` and its
  compose file `data/testkit.yaml`, which no deploy reads. The App template is that file with
  `data/testkit_app.yaml`, its image is `testkit.Dockerfile`, and `scripts/release_testkit.sh`
  publishes both.
- A module imports only these modules of the SDK (`tests/test_architecture_guards.py`):

| Module | May import |
|---|---|
| `_core` | — |
| `_llm_replay`, `_runner`, `_schema_gate`, `_telemetry_runtime`, `analytics`, `config`, `storage` | `_core` |
| `telemetry` | `_core`, `_telemetry_runtime`, `config` |
| `http` | `_core`, `telemetry` |
| `auth` | `_core`, `http`, `storage` |
| `llm` | `_core`, `_llm_replay`, `telemetry` |
| `service` | `_core`, `_telemetry_runtime`, `analytics`, `config`, `telemetry` |
| `delivery` | `_core`, `_runner`, `_schema_gate`, `config` |
| `_testkit_check` | `analytics`, `llm`, `storage`, `telemetry` |
| `_testkit_pytest` | `testkit` |
| `testkit` | — (the testkit image runs it as the script `/testkit.py`) |

- The core needs `pydantic`, `pyyaml` and `opentelemetry-api` only. A module imports an optional
  package (`httpx`, `fastapi`, `psycopg`, `redis`, `boto3`, `pydantic_ai`, the OpenTelemetry
  SDK) when a function needs it, and an import reads no data file.
- A contract or settings model subclasses `_core.ContractModel` (frozen, no extra fields).

## Public names

- A name in the `__all__` of a public module is public; prefix each other name with `_`.
  `tests/contract_freeze_baseline.json` lists the public names of the newest release.
- A new public name needs a real caller. A removed one needs its callers changed in the same
  change, or a release note that names the replacement.
- Each public name is in the document of its module (`docs/<module>.md`); the guard test checks
  it.

## Tests

- One test module for each public module (`tests/test_<module>.py`). Tests call public names
  only, and read what a real receiver gets (a local HTTP server, an OTLP receiver) where they
  can.
- Before a pull request, run lint and the tests of the change in one process:
  `uv run --no-sync ruff check . && uv run --no-sync ruff format --check . && uv run --no-sync pytest tests/test_<module>.py -x`.
  CI runs the full matrix (Python 3.11–3.13), `extras-smoke`, the README examples, the
  `canary-todo` stack, `testkit` (each stand-in started from the wheel) and `starter-copy` (`starter/` copied out, locked and brought up with the App template of this tree;
  `rm -rf dist && uv build --wheel -o dist && scripts/starter_copy_check.sh dist/infra2_sdk-*.whl`
  replays it).
- `testkit.yaml` names the published image of the testkit, so a local run of a change of the
  receivers builds the image of the tree and names it:
  `rm -rf dist && uv build --wheel -o dist && docker build -f testkit.Dockerfile -t infra2-testkit:local .`,
  then `TESTKIT_IMAGE=infra2-testkit:local uv run python -m infra2_sdk.testkit up llm`.
- A change of behavior shows mutation evidence in its pull request: one edit at a time, and the
  test that fails for it.

## Release checklist

A release publishes an immutable wheel, images and App template, so check items 1 to 5 before the
release pull request merges. **Auto** items fail CI or the release workflow by themselves.

Changes wait in the `## Unreleased` part of `CHANGELOG.md`, and one release holds a batch.
Each release is a new Canary image and an infra2 pin PR, so fewer releases mean fewer Staging
trains.

1. **Version** — `scripts/bump_version.sh patch|minor|major`. `pyproject.toml` holds the
   version; the script writes `uv.lock`, the wheel URL of `starter/pyproject.toml`, the template
   tag of `starter/compose.yaml`, the workflow tags of `starter/ci.yml`, the image tag of
   `src/infra2_sdk/data/testkit.yaml` and the
   heading of the `## Unreleased` section. No other file holds it. *Auto*: the guard test (the
   starter URL, workflow tags and template tag, the testkit image tag), the Canary image build
   (`uv export --locked`).
2. **Changes** — the section in `CHANGELOG.md` names each incompatible change
   and what replaces it. For each removed name or parameter, a search of infra2
   and truealpha. *Manual*.
3. **Compatibility** — the rule of README "Versions": a line that an App pins changes
   incompatibly only on a new minor line, and a new minor line needs an incompatible change.
   *Auto*: `scripts/check_minor_bump.py` (the `package` job, `auto-release.yml` and `release.yml`) compares the
   public API with the newest older release tag and refuses a new minor or major line when
   nothing was removed, renamed or narrowed; its message names the patch version to use. It
   reads `__all__` of the public modules (parameters, fields, `Literal` members, methods, enum
   members), the command-line options and sub-commands, the cells and capabilities of
   `stages.yaml`, and the inputs, outputs and secrets of each reusable workflow. It cannot see
   a stricter validator or a narrower type: declare such a change in the `## [X.Y.0]` section
   of the CHANGELOG as a line `- **Incompatible**: <what an App changes>`. Run it on the committed
   version bump (before that commit it reports no bump):
   `uv run --no-project --with pyyaml python scripts/check_minor_bump.py`.
   *Manual*: the rest.
4. **Merged changes** — each pull request of the release passed CI and, for a change of
   behavior, an independent review with no open high or middle finding. *Manual*.
5. **Documents** — README and `docs/<module>.md` state only what the code does.
   *Auto*: the public names and the links (guard test), the README examples
   (`tests/test_readme_examples.py`). *Manual*: each other sentence.
6. **Tag** — merging the release pull request releases it: when `ci.yml` passes on the merge
   commit, `auto-release.yml` tags it `vX.Y.Z` and publishes. Push the tag by hand only when no
   tag appears, or that job asks for it because GitHub refused its tag (#445); `release.yml` then
   publishes. *Auto*: both refuse a commit that is not on the branch of its line
   (`scripts/check_release_branch.sh`: `main`, or `release/X.Y` for an older line), and publish
   the wheel, the Canary image, the testkit image and the App template. `release.yml` also
   refuses a tag that is not `version`, or a commit without a green CI. CI checks that the Canary
   image runs that SDK version, and the release tags that image. A second run keeps the release
   and the image that exist: `scripts/registry_tag_digest.sh` reads the registry first, and the
   job fails when the registry gives no clear answer.
7. **Staging** — infra2 opens the pull request that pins its Canary slot to the release. The
   same pull request moves the SDK lock of infra2 to the release (`from_dict(..., strict=False)`
   strips legacy unknown/retired keys during rollback while `strict=True` / `delivery doctor`
   validates authored manifests strictly). Merge it through the infra2 merge gate; after the Staging train,
   `python -m tools.canary_verify --env staging --require-llm` must pass. infra2 holds the App
   pins until then. A failure is fixed in a new patch release.

## Maintenance lines

An older minor line `X.Y` gets a patch release from its branch `release/X.Y` (#350), and only
from it. The branch takes security fixes and the files that the Canary App of the line needs,
nothing more. The ruleset `release lines` protects each `release/X.Y`: a pull request and the
checks `test`, `extras-smoke` and `canary-todo` are required, and no force push or deletion is
permitted. A line cut
from v4.18.7 or older has no `scripts/bump_version.sh`: follow the checklist of its own branch.

1. **Fix on `main` first** — merge the fix to `main` through a pull request, as for each change.
2. **Branch** — when `release/X.Y` does not exist, make it from the newest tag `vX.Y.Z` of
   the line. GitHub reads the workflows of the pushed commit, and a tag made before #350 has
   the old ones. So the first pull request to the branch adds the release tooling of #350
   and of #324 Slice 11: copy `scripts/check_release_branch.sh`,
   `scripts/registry_tag_digest.sh` and `tests/test_release_workflow.py` from `main`
   (`git checkout main -- <file>`), and apply only the workflow change of each of the two
   commits (`git show <commit> -- .github/workflows | git apply -3`). Do not copy the
   workflows whole: the CI jobs of `main` test extras that an older line does not have.
3. **Cherry-pick** — open a pull request to `release/X.Y` with `git cherry-pick -x <sha>` of the
   fix, and the patch increment of the release checklist (version, CHANGELOG section). CI runs
   on the pull request and on the push to `release/X.Y`.
4. **Tag** — steps 1 to 6 of the release checklist apply: `auto-release.yml` also tags the merge
   commit on `release/X.Y` as `vX.Y.Z+1` after its green CI. For step 7, the Canary of line `X.Y` in infra2 deploys the patch, not the
   Canary of the newest line ([infra2#2239](https://github.com/wangzitian0/infra2/issues/2239)). The release is not the latest GitHub release.


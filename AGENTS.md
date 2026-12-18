# Infra2 SDK AI Agent Rules

> **Authority boundary:** This repository owns its own `AGENTS.md` directly. Standing merge authority applies when every CI check and review gate passes. **Production reservation:** this repository has no production path (owner instruction, 2026-10-26: an SDK release tag runs with no environment and no approval). A release tag publishes a wheel and changes nothing that production runs. A consumer pins the wheel by URL and sha256 in its lock file. SDK code, gate code included, reaches production only through a consumer pin bump, which that consumer's merge gate and production path review.

## Production reservation

The single definition of the production reservation. Other tiers, skills and gates point here.

- **Only a production change returns to the owner.** A production change alters what production runs or stores (deploy, promote or apply to production; production secret write; manual production data write or deletion; production DNS, route or host change; unrecallable release; or scheduled unapproved production code). Each Repo tier names its production paths. A path can be a merge or a release-checkout pull.
- **Approval:** the owner approves the exact commit SHA or release tag of each production change, and is present when it runs. A "deploy" reply covers only the release that it names. Immediately before a production dispatch, get a live reply from the owner.
- **Self-guard:** an edit that removes, narrows or redefines the production reservation needs the owner's approval of its head SHA. This includes an edit that makes fewer production runs wait for the owner (deploy-path approval check, production job classification, or production environment settings). It also covers removing or weakening a pin of this section, its pin test, or the required check that runs the test.
- **Everything else is the agent's:** in any repository the owner owns, every non-production change (including `dev_env` outside the self-guard), staging and canary deploy, release tag, rule text, skill, gate/release code, and required-check edit. Before merging gate or release code, an independent read-only reviewer inspects the head SHA and states whether the gate gets stricter, equal or looser. A looser edit in the self-guard follows the self-guard.
- **Every other hold is a defect:** a rule, skill, label or gate holding non-production work for the owner is a defect. Do the work, then fix the hold. `ws_owner_scope` fails on it.

## SDK role and contract boundaries

The `infra2-sdk` repository owns the public code contract between `infra2` and downstream applications (`finance_report`, `truealpha`).

1. **Contract and open-protocol adapter boundary (P1):** Own pure data contracts, offline validators, and explicitly invoked open-protocol adapters (`boto3`, `psycopg`, `redis`, `httpx`, `fastapi`, `uvicorn`, `opentelemetry`, `pydantic-ai-slim`). Never add import-time I/O, network calls, or global provider configuration (`tests/test_architecture_guards.py`). Applications must run and pass CI with plain environment variables and zero `infra2` runtime dependency.
2. **One source per fact and Manifest v3 supply chain (P2):** `EnvironmentManifest` (`contract_version == 3`) holds the application variable schema with platform supply metadata kept in `infra2`. Cross-repository generic libraries across 8 modules (`config`, `telemetry`, `analytics`, `http`, `service`, `storage`, `llm`, `delivery`) live here so applications do not duplicate infrastructure logic. `LlmSettings.from_env()` reads `LLM_*_MODEL` roles directly from `shared_env.yaml` with no hardcoded model defaults.
3. **Public surface with a caller (P3):** Each public name that a module defines is in `__all__`, and each name in `__all__` is imported by a module of `canary/todo`. A name that only `infra2` uses is in the exception table of `tests/test_architecture_guards.py`, with its reason. Prefix internal helpers with `_`.
4. **Locked environment reads and bidirectional guards (P4):** `tests/test_config.py` and `tests/test_architecture_guards.py` guard `RuntimeEnvKey` 1:1 parity with `shared_env.yaml` (including `PORT`), package exports, lazy imports, black-box public-surface-only tests, and the documents: each public name is in `docs/<module>.md`, and the README version and links match the code. Keep `README.md` and `docs/<module>.md` accurate.
5. **Pragmatic compatibility and release hygiene (P5):** Runtime and schema contracts subclass `ContractModel` (`_core.py`); keep additive config/field changes backwards-compatible where consumers depend on them. Do not add compatibility shims for unused symbols. A change under `src/infra2_sdk/` does not need a release. A release PR updates `pyproject.toml`, `uv.lock`, `CHANGELOG.md` and `README.md` together, by the release checklist of `CONTRIBUTING.md`.

## Reference Apps

`starter/` is the smallest App. `canary/todo` is the starter plus probes. They may differ only in which probes exist: a change to one goes to the other, or it is a probe. Known gap: `canary/todo` mounts its own `/api/health` (HTTP 503 when `unhealthy`), and the starter uses the route of `init_service`.

## Four decision axes

New code and review follow these four rules (`infra2-sdk#413`):

1. **Manifest:** an App reads its own manifest strictly. A tolerant read is an explicit `strict=False`, for a reader of a manifest that another repository wrote with another SDK version. `from_dict` and `from_file` of both manifest classes default to `strict=True`.
2. **Health:** health is read from the body (`status`). HTTP 200 means that the process answers.
3. **Retry:** a retry lives in one layer.
4. **Redaction:** redaction does not damage ordinary words. A log shows the key of a declared variable, not its value.

**Adapter standard.** An adapter is built from the environment (`from_env`), hands out the native client (`client()` on `Redis` and `S3`; `connect()`, `connection()` and `pool()` on `Postgres`), and has a redacted `probe()`. `storage.py` meets it.

## Merge gate and release lifecycle

- Unresolved review findings weighted by literal `severity: <level>` tags (`>= 1.0` blocks merge; `dev_env` `prr` skill).
- Required CI jobs in `.github/workflows/ci.yml` (`test` across Python 3.11–3.13, `package`, `extras-smoke` across `core`, `telemetry`, `http`, `fastapi`, `postgres`, `redis`, `s3`, `llm`, `all`, `canary-todo`, and `starter-copy`) must pass on the current `head SHA`.
- Merging to `main` is Stage 1 (Code Landed). The agent pushes a `vX.Y.Z` tag when a consumer needs the change. The tag triggers `.github/workflows/release.yml`, which publishes the wheel with no approval.

## Load on demand

| Task | Read |
|---|---|
| Read the layout, import rules and release checklist | [`CONTRIBUTING.md`](CONTRIBUTING.md) |
| Check installation, quick start and the module index | [`README.md`](README.md) |
| Check how one module behaves | `docs/<module>.md` (linked from `README.md`) |
| Verify package layout and architecture guards | [`tests/test_architecture_guards.py`](tests/test_architecture_guards.py) |

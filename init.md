# infra2-sdk Project Charter (`init.md`)

`infra2-sdk` owns the pure runtime contracts and standard open-protocol adapters shared by `infra2`, downstream applications (`finance_report`, `truealpha`), and `canary/todo`.

## Architectural Boundaries (P1–P5)

1. **Contract and adapter boundary (P1)**:
   - `infra2_sdk.config` owns `EnvironmentTier`, `RuntimeEnvKey`, `SHARED_ENV`, and offline/startup validation (`EnvironmentManifest`, `assert_env`) against `src/infra2_sdk/data/shared_env.yaml`.
   - Domain adapters (`Postgres`, `Redis`, `S3` in `storage`; `LlmSettings` in `llm`) read their canonical environment variables only when `.from_env()` is called.
   - `infra2_sdk` carries zero Vault, Traefik, Compose, or deployment control-plane logic; those stay in `infra2`.
2. **Strict bottom-up DAG and zero-I/O lazy core (P2)**:
   - Core depends only on `pydantic>=2.7,<3`, `pyyaml>=6.0,<7`, and `opentelemetry-api>=1.24,<2`.
   - Internal dependencies flow strictly bottom-up with zero lateral or reverse imports across the 7 public modules (`config`, `telemetry`, `http`, `service`, `storage`, `llm`, `delivery`): `_core` -> (`_schema_gate`, `_telemetry_runtime`), `config` -> `telemetry` -> `http` / `service`, `storage` -> `_core`, `http` -> `llm`, and `delivery` -> (`_core`, `_schema_gate`).
   - All seven public modules load optional drivers (`opentelemetry-sdk`, `httpx`, `fastapi`, `uvicorn`, `psycopg`, `redis`, `boto3`, `pydantic-ai-slim`) lazily with zero import-time filesystem, network, or global OTel mutation.
3. **One contract base (P3)**:
   - Shared configuration and manifest models inherit `infra2_sdk._core.ContractModel` (`frozen=True`, `extra="forbid"`, `populate_by_name=True`).
4. **Minimal MECE public surface (P4)**:
   - Every symbol in each module's `__all__` (`31` total exports across `7` modules) injects `infra` schemas or policies while leaving open-source package interfaces unchanged across `infra2`, `finance_report`, `truealpha`, and `canary/todo`.
   - `tests/test_architecture_guards.py` enforces `__all__` parity for each name that a module binds at module level (imports excluded), strict DAG AST imports, `RuntimeEnvKey` / `SHARED_ENV` parity with `shared_env.yaml` (including `PORT`), black-box public-surface-only test isolation, OpenAPI schema naming, optional-extra alignment, and `README.md` table accuracy.
5. **End-to-end Canary proof (P5)**:
   - `canary/todo` exercises all seven modules against real PostgreSQL, Redis, RustFS S3, OTLP HTTP, worker `SIGTERM` lifecycle, `delivery check-schema`, delivery hooks, and VCR LLM cassettes (`scripts/check_canary_standalone.sh`).

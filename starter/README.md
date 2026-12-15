# App Starter

Copy this directory directly into the root of a new FastAPI repository for `infra2`.
No file renames or Canary exceptions are needed.

## Start a new App

1. Copy all files from `starter/` to the repository root and move `ci.yml` to `.github/workflows/ci.yml`.
2. Replace `starter-app`, `starter/app`, and `ghcr.io/OWNER/starter-app` in `app.py`, `runtime-hooks.manifest.json`, and `.github/workflows/ci.yml`.
3. Update `settings.py` and `schema.py`, then generate the lockfile and manifest:

   ```bash
   uv lock
   uv run python -m infra2_sdk.config export settings:Settings --json env.manifest.json
   uv run python -m infra2_sdk.delivery doctor
   uv run python -m infra2_sdk.delivery run local.pre
   ```

4. Push `main` and tag `v0.1.0` on `main`. For `infra2` deploy wiring, see `docs/onboarding/07.new-service-sop.md`.

For a complete platform-probe reference App rather than a clean Starter, see [canary/todo/README.md](../canary/todo/README.md).
For Next.js frontends, see [docs/frontend.md](../docs/frontend.md).

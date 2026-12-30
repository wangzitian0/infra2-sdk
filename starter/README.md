# App Starter

Copy the files of this directory into the root of a new FastAPI repository for `infra2`, then
replace the three placeholder names of step 2.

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

4. Run the App with its services. This needs Docker with Compose:

   ```bash
   docker compose up --build --wait
   curl http://127.0.0.1:8000/health
   curl http://127.0.0.1:8000/api/items
   docker compose down --volumes
   ```

   `compose.yaml` includes the App template of the testkit
   ([docs/testkit.md](../docs/testkit.md)): it starts the stand-ins, checks them, and builds and
   starts the App with its migrations. Settings of the App go into `compose.override.yaml`.
   To develop inside one container beside the stand-ins (using `ghcr.io/wangzitian0/infra2-devenv`,
   which presets the stand-in environment variables), use `.devcontainer/` with
   `devcontainer up --workspace-folder .` (runs `uv sync` and `alembic upgrade head`) and
   `devcontainer exec --workspace-folder . uv run pytest`.
5. Push `main` and tag `v0.1.0` on `main`. For `infra2` deploy wiring, see `docs/onboarding/07.new-service-sop.md`.

For a complete platform-probe reference App rather than a clean Starter, see [canary/todo/README.md](../canary/todo/README.md).
For the optional minimal Next.js frontend (no Node or Redis needed if you delete `web/`), see
[web/README.md](web/README.md) and [docs/frontend.md](../docs/frontend.md).

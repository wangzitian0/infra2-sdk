# App Starter

Copy the files of this directory into the root of a new FastAPI repository for `infra2`, then
replace the three placeholder names of step 2.

## Start a new App

1. Copy all files from `starter/` to the repository root and move `ci.yml` to `.github/workflows/ci.yml`.
2. Replace `starter-app` and `ghcr.io/OWNER/starter-app` in `app.py` and `.github/workflows/ci.yml`.
3. Update `settings.py`, `schema.py` and `tasks.manifest.json` (the tasks of the App, see
   [docs/delivery.md](../docs/delivery.md)), then generate the lockfile and manifest:

   ```bash
   uv lock
   uv run python -m infra2_sdk.config export settings:Settings --json env.manifest.json
   uv run python -m infra2_sdk.delivery check-tasks tasks.manifest.json
   uv run pytest tests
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
   Like Docker Compose itself, `compose.override.yaml` is auto-loaded only when the base file uses
   a default Compose filename (`compose.yaml`, `compose.yml`, `docker-compose.yaml`, or
   `docker-compose.yml`). For a non-default compose file (such as `compose.prod.yaml`), pass
   `override_file` explicitly to apply a run-only override.
   To develop inside one container beside the stand-ins (using `ghcr.io/wangzitian0/infra2-devenv`,
   which presets the stand-in environment variables), use `.devcontainer/` with
   `devcontainer up --workspace-folder .` (runs `uv sync` and `alembic upgrade head`) and
   `devcontainer exec --workspace-folder . uv run pytest`.
5. Push `main` so CI verifies the App and publishes `<image>:<sha7>`. Until a release tag exists,
   the `release-tag` job skips cleanly instead of failing `main`. Cut the first release by
   promoting the verified `<image>:<sha7>` image and pushing `v0.1.0`:

   ```bash
   docker buildx imagetools create --prefer-index=false -t <image>:v0.1.0 <image>:<sha7>
   git tag v0.1.0 && git push origin v0.1.0
   ```

   After `v0.1.0` exists, `release-tag` automatically tags and promotes patch releases from green
   `main` commits (with no extra image build). To cut a `minor` or `major` release, run the `CI`
   workflow via `workflow_dispatch` on `main` with `bump` set to `minor` or `major`.
   For `infra2` deploy wiring, see `docs/onboarding/07.new-service-sop.md`.

For a complete platform-probe reference App rather than a clean Starter, see [canary/todo/README.md](../canary/todo/README.md).
For the optional minimal Next.js frontend (no Node or Redis needed if you delete `web/`), see
[web/README.md](web/README.md) and [docs/frontend.md](../docs/frontend.md).

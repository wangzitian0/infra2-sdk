# App Starter

Copy the files of this directory into the root of a new FastAPI repository, then
replace the three placeholder names of step 2.

## Start a new App

1. Copy all files from `starter/` to the repository root and move `ci.yml` and `sandbox.yml` to `.github/workflows/ci.yml` and `.github/workflows/sandbox.yml`.
2. Replace `starter-app` and `ghcr.io/OWNER/starter-app` in `app.py` and `.github/workflows/ci.yml`.
3. Update `settings.py` and `schema.py`, then generate the lockfile and manifest:

   ```bash
   uv lock
   uv run python -m infra2_sdk.config export settings:Settings --json env.manifest.json --include-shared-env runtime_identity telemetry browser_telemetry analytics storage llm jobs notify auth
   uv run pytest tests
   ```

4. Run the App with its services in a sandbox. This needs Docker with Compose:

   ```bash
   uv run python -m infra2_sdk.testkit sandbox up --ref HEAD --json
   uv run python -m infra2_sdk.testkit sandbox check
   uv run python -m infra2_sdk.testkit sandbox down
   ```

   Pass `--bind-host 0.0.0.0 --public-host <host>` when a remote browser signs in (the sandbox
   adds a digest-pinned TLS proxy because session cookies are always `Secure`). Each sandbox
   removes itself automatically when `--ttl` (default `2h`) expires.
   `compose.yaml` includes the App template of the testkit
   ([docs/testkit.md](https://github.com/wangzitian0/infra2-sdk/blob/main/docs/testkit.md)): it starts the stand-ins, checks them, and builds and
   starts the App with its migrations. Settings of the App go into `compose.override.yaml`.
   Like Docker Compose itself, `compose.override.yaml` is auto-loaded only when the base file uses
   a default Compose filename (`compose.yaml`, `compose.yml`, `docker-compose.yaml`, or
   `docker-compose.yml`). For a non-default compose file (such as `compose.prod.yaml`), pass
   `override_file` explicitly to apply a run-only override.
   To develop inside one container beside the stand-ins (using `ghcr.io/wangzitian0/infra2-devenv`,
   which presets the stand-in environment variables), use `.devcontainer/` with
   `devcontainer up --workspace-folder .` (runs `uv sync`, `alembic upgrade head`, and forwards
   port `8000` to the host) and `devcontainer exec --workspace-folder . uv run pytest`. Set
   `COMPOSE_PROFILES=openpanel,llm,prefect,mail,oauth` in `.env` **before** the first
   `devcontainer up` when you need the optional stand-ins; if `dev` is already up, start them with
   `docker compose -f compose.yaml -f .devcontainer/compose.yaml --profile openpanel --profile llm --profile prefect --profile mail --profile oauth up -d --wait openpanel llm prefect mail oauth`.

5. Deploy on a plain server with Docker and Compose (no platform required):

   Create `.env` with the variables declared in `env.manifest.json` (use URL-safe passwords in
   `DATABASE_URL` and `REDIS_URL`; no default passwords exist in `compose.prod.yaml`):

   ```bash
   cat > .env <<'EOF'
   ENVIRONMENT=production
   DATABASE_URL=postgresql://starter:<url-safe-password>@postgres:5432/starter
   REDIS_URL=redis://:<url-safe-password>@redis:6379/0
   WEBHOOK_SECRET=<random-secret>
   AUTH_TOKEN_SECRET=<random-secret-at-least-32-chars>  # e.g. openssl rand -hex 32
   APP_PUBLIC_URL=https://app.example.com
   EOF
   ```

   Start PostgreSQL, Redis, and the App (and optionally the digest-pinned Caddy TLS front or
   `web/compose.yaml` overlay; session cookies are always `Secure`, so sign-in off localhost
   requires `--profile tls`):

   ```bash
   docker compose -f compose.prod.yaml up -d --build --wait
   docker compose -f compose.prod.yaml --profile tls up -d --build --wait
   docker compose -f compose.prod.yaml -f web/compose.yaml --profile tls up -d --build --wait
   ```

   With `--profile tls` and `web/compose.yaml`, set `TLS_UPSTREAM=web:3000` and
   `WEB_FORWARDED_ALLOW_IPS=tls` in the shell or `.env` so Caddy routes to `web` without a startup
   race and `web` preserves the client address forwarded by `tls`. For local/private hostnames
   (`.internal`, `.local`, `.test`, or private IPv4/IPv6 addresses), Caddy serves an internal TLS
   certificate automatically. Use unencoded URL-safe passwords (and the default Redis user) in
   `DATABASE_URL` and `REDIS_URL`.

6. Push `main` so CI verifies the App and publishes `<image>:<sha7>`. Until a release tag exists,
   the `release-tag` job skips cleanly instead of failing `main`. Cut the first release by
   promoting the verified `<image>:<sha7>` image and pushing `v0.1.0`:

   ```bash
   docker buildx imagetools create --prefer-index=false -t <image>:v0.1.0 <image>:<sha7>
   git tag v0.1.0 && git push origin v0.1.0
   ```

   After `v0.1.0` exists, `release-tag` automatically tags and promotes patch releases from green
   `main` commits (with no extra image build). To cut a `minor` or `major` release, run the `CI`
   workflow via `workflow_dispatch` on `main` with `bump` set to `minor` or `major`.
   For platform deployment wiring, see [docs/contract.md](https://github.com/wangzitian0/infra2-sdk/blob/main/docs/contract.md).

For a complete platform-probe reference App rather than a clean Starter, see
[canary/todo/README.md](https://github.com/wangzitian0/infra2-sdk/blob/main/canary/todo/README.md).
For the optional minimal Next.js frontend (no Node needed if you delete `web/`; the backend mounts
`infra2_sdk.auth` on Redis), see [web/README.md](web/README.md) and
[docs/frontend.md](https://github.com/wangzitian0/infra2-sdk/blob/main/docs/frontend.md).

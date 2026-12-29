# Frontend Integration (Next.js / TypeScript)

`infra2-sdk` is Python-only for backend services. Frontend containers (such as Next.js) integrate with the platform through two standard browser telemetry capabilities and a hand-written environment manifest.

## 1. Environment variables (`x-capabilities`)

In your `infra2` `compose.yaml`, enable `browser_otel` and (optionally) `openpanel` under `x-capabilities`:

```yaml
services:
  frontend:
    x-capabilities:
      browser_otel: {}
      openpanel:
        script: true
```

`infra2` injects these variables automatically at deploy time:

- `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`: public OTLP HTTP traces URL (CORS origins come from `harness/apps.yaml`).
- `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`: canonical environment name (`production`, `staging`, `canary`, or `commit-<sha>`).
- `NEXT_PUBLIC_GIT_SHA`: deployed short SHA or release tag.
- `OPENPANEL_CLIENT_ID`, `OPENPANEL_API_URL`, `OPENPANEL_SCRIPT_URL`, `OPENPANEL_ENVIRONMENT` (when registered in `infra2`).

## 2. Manifest (`env.manifest.json`)

For a non-Python frontend component, declare its injected `NEXT_PUBLIC_*` and OpenPanel variables in a `contract_version: 3` JSON manifest in the App repository (same format emitted by `python -m infra2_sdk.config export`):

```json
{
  "contract_version": 3,
  "source": "apps/frontend",
  "fields": [
    {"field": "next_public_otel_exporter_otlp_endpoint", "env": "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "telemetry"},
    {"field": "next_public_deployment_environment", "env": "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "telemetry"},
    {"field": "next_public_git_sha", "env": "NEXT_PUBLIC_GIT_SHA", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "telemetry"}
  ]
}
```

## 3. Optional starter frontend (`starter/web/`)

For a new App, copy the optional Next.js (App Router, TypeScript) frontend from
[`starter/web/`](../starter/web/README.md). It includes `openapi-typescript` generation with a
drift check (`npm run types` / `npm run types:check`), a same-origin `/api/*` proxy that strips
untrusted `X-Forwarded-For` headers (see [docs/auth.md](auth.md)), optional `/login`, `/register`,
and sign-out flows for `/api/auth/*`, a standalone Node 22 `Dockerfile`, and an optional
`compose.yaml` overlay. Removing `web/` leaves `starter/` with no Node and no Redis.

## 4. Browser telemetry in Next.js vs SSR HTML

- **Server-rendered Python HTML**: render `op1.js` (`window.op('init', ...)` + `window.op('setGlobalProperties', ...)`) and browser OTLP spans in the application UI layer (see `canary/todo/ui.py` and `canary/todo/app.py`), while backend product events go through `infra2_sdk.analytics.track_event()`.
- **Next.js App**: use the official `@openpanel/nextjs` package with `OPENPANEL_CLIENT_ID` / `OPENPANEL_API_URL`; the package does the sending, so the App keeps no event queue of its own, and the backend sends its events with `track_event` only (`docs/analytics.md`). Send browser page-load spans to `process.env.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT` (standard OTLP/HTTP JSON `resourceSpans` payload with `service.name`, `deployment.environment.name`, and `service.version`).

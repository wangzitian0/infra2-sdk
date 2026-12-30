# Frontend Integration (Next.js / TypeScript)

`infra2-sdk` is Python-only for backend services. Frontend containers (such as Next.js) integrate through the shared browser telemetry environment variables and a hand-written environment manifest.

## 1. Environment variables

Configure the frontend container with the shared environment variables from [`src/infra2_sdk/data/shared_env.yaml`](../src/infra2_sdk/data/shared_env.yaml):

- `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`: public OTLP HTTP traces URL (with CORS allowing the frontend origin).
- `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`: canonical environment name (`production`, `staging`, `preview`, `github_ci`, `local_test`, or `local_dev`).
- `NEXT_PUBLIC_GIT_SHA`: deployed short SHA or release tag.
- `OTEL_SERVICE_NAME`: service name reported on browser spans (defaults to `starter-web` in `starter/web/`).
- `OPENPANEL_CLIENT_ID`, `OPENPANEL_API_URL`, `OPENPANEL_SCRIPT_URL`, `OPENPANEL_ENVIRONMENT` (optional; when unset, browser analytics is a no-op).

In Next.js App Router, read these values in a dynamic Server Component (`export const dynamic = "force-dynamic"`) and pass them to the client telemetry component so a single prebuilt container image accepts runtime values without build-time inlining.

## 2. Manifest (`env.manifest.json`)

For a non-Python frontend component, declare its injected `NEXT_PUBLIC_*` and OpenPanel variables in a `contract_version: 3` JSON manifest in the App repository (same format emitted by `python -m infra2_sdk.config export`):

```json
{
  "contract_version": 3,
  "source": "apps/frontend",
  "fields": [
    {"field": "next_public_otel_exporter_otlp_endpoint", "env": "NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "browser_telemetry"},
    {"field": "next_public_deployment_environment", "env": "NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "browser_telemetry"},
    {"field": "next_public_git_sha", "env": "NEXT_PUBLIC_GIT_SHA", "required": false, "has_default": true, "sensitive": false, "empty_ok": true, "group": "browser_telemetry"}
  ]
}
```

## 3. Optional starter frontend (`starter/web/`)

For a new App, copy the optional Next.js (App Router, TypeScript) frontend from
[`starter/web/`](../starter/web/README.md). It includes `openapi-typescript` generation with a
drift check (`npm run types` / `npm run types:check`), a same-origin `/api/*` proxy that strips
untrusted `X-Forwarded-For` headers (see [docs/auth.md](auth.md)), optional `/login`, `/register`,
and sign-out flows for `/api/auth/*`, optional browser telemetry via the official OpenTelemetry web
packages and `@openpanel/nextjs` (no-op when endpoints are unset), a dynamic runtime
`Content-Security-Policy` in `src/proxy.ts`, a standalone Node 22 `Dockerfile`, and an optional
`compose.yaml` overlay. Removing `web/` leaves `starter/` with no Node and no Redis.

## 4. Browser telemetry in Next.js vs SSR HTML

- **Server-rendered Python HTML**: render `op1.js` (`window.op('init', ...)` + `window.op('setGlobalProperties', ...)`) and browser OTLP spans in the application UI layer (see `canary/todo/ui.py` and `canary/todo/app.py`), while backend product events go through `infra2_sdk.analytics.track_event()`.
- **Next.js App**: use the official `@openpanel/nextjs` package (`OpenPanel`) with `OPENPANEL_CLIENT_ID` / `OPENPANEL_API_URL`, and the official OpenTelemetry web packages (`@opentelemetry/sdk-trace-web`, `@opentelemetry/sdk-trace-base`, `@opentelemetry/exporter-trace-otlp-http`, `@opentelemetry/resources`, `@opentelemetry/api`) with `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT`. The official packages handle sending, so the App keeps no custom exporter or event queue of its own, and the backend sends its events with `track_event` only (`docs/analytics.md`).

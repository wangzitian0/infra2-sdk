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
- `NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT`: canonical environment name (`production`, `staging`, `pr-N`).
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

## 3. Browser telemetry in Next.js vs SSR HTML

- **Server-rendered Python HTML**: call `infra2_sdk.telemetry.browser_otel_script_snippet()` and `infra2_sdk.telemetry.openpanel_script_snippet()` (see `canary/todo/app.py` and `canary/todo/ui.py`).
- **Next.js App**: use `@openpanel/nextjs` with `OPENPANEL_CLIENT_ID` / `OPENPANEL_API_URL`, and send browser page-load spans to `process.env.NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT` (standard OTLP/HTTP JSON `resourceSpans` payload with `service.name`, `deployment.environment.name`, and `service.version`).

# Optional Next.js Frontend (`starter/web/`)

A minimal Next.js (App Router, TypeScript) frontend for Apps started from `starter/`.
It is **completely optional**: deleting `web/` leaves `starter/` as a backend-only App with no
Node.js dependency.

## What is included

- **Same-origin `/api/*` proxy** (`src/app/api/[...path]/route.ts`, `proxy.ts`, `proxy-peer.mjs`):
  forwards `/api/*` to `${API_URL}` (default `http://app:8000`). Preserves `Sec-Fetch-Site`,
  `Origin`, `Cookie`, `Authorization`, `Content-Type`, and `Set-Cookie`. Preloaded `proxy-peer.mjs`
  captures the TCP peer IP and original wire `X-Forwarded-For` before Next.js mutates headers,
  signed with a per-process token. `proxy.ts` strips hop-by-hop, `x-starter-*`, and client-supplied
  forwarding headers, then sets `X-Forwarded-For` to the real peer IP unless that peer matches
  `FORWARDED_ALLOW_IPS` (default empty: trust no proxy; `compose.yaml` sets
  `APP_FORWARDED_ALLOW_IPS:-web` on `app` and `WEB_FORWARDED_ALLOW_IPS:-` on `web`).
  See [docs/auth.md](https://github.com/wangzitian0/infra2-sdk/blob/main/docs/auth.md) for the proxy trust rule.
- **Generated OpenAPI types** (`src/lib/api/schema.ts`, `src/lib/api/client.ts`): generated
  from the backend's OpenAPI JSON with `openapi-typescript`, with a drift check script.
- **Minimal pages**: `/` lists items (`GET /api/items`; authenticated writes use `POST /api/items`);
  `/login`, `/register`, `/reset-password`, `/verify-email`, and the sign-out button call
  `/api/auth/*` mounted by `starter/app.py`.
- **Optional browser telemetry** (`src/components/BrowserTelemetry.tsx`, `src/lib/telemetry.ts`,
  `src/proxy.ts`): sends page-load spans via the official OpenTelemetry web packages when
  `NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT` is set, and screen views via `@openpanel/nextjs` when
  `OPENPANEL_CLIENT_ID` and `OPENPANEL_API_URL` are set. When unset, both are complete no-ops.
  `src/proxy.ts` sets `Content-Security-Policy` per request so runtime telemetry origins work in
  `connect-src`.
- **Container files**: multi-stage standalone Node 22 `Dockerfile` and optional
  `compose.yaml` overlay (works with both `compose.yaml` and `compose.prod.yaml`).

## Run locally with Compose

From the App root (where `compose.yaml` lives):

```bash
docker compose -f compose.yaml -f web/compose.yaml up --build --wait
```

The frontend listens on `http://127.0.0.1:3000` (override with `WEB_PORT`).

## Deploy on a plain server with Compose

From the App root with `.env` populated as in [starter/README.md](https://github.com/wangzitian0/infra2-sdk/blob/main/starter/README.md):

```bash
TLS_UPSTREAM=web:3000 WEB_FORWARDED_ALLOW_IPS=tls \
  docker compose -f compose.prod.yaml -f web/compose.yaml --profile tls up -d --build --wait
```

## Install, typecheck, test, build

```bash
cd web
npm ci
npm run types:check
npm run typecheck
npm run lint
npm test
npm run build
```

## Regenerate OpenAPI types

Whenever a backend route or schema changes:

```bash
cd web
npm run types
```

`npm run types:check` exits non-zero when `src/lib/api/schema.ts` is out of date with `app.py`.
Set `OPENAPI_PYTHON` if your backend virtualenv is not at `../.venv/bin/python`.

## Remove `web/` if not needed

```bash
rm -rf web
```

`compose.yaml`, `compose.prod.yaml`, `pyproject.toml`, and `Dockerfile` in `starter/` do not
reference `web/` or Node.

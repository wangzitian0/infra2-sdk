#!/usr/bin/env bash
# End-to-end check for the optional starter/web/ Next.js frontend (#522):
#   1. OpenAPI drift check passes for starter/app.py, and fails (counter-example) once /api/auth/*
#      is mounted without regenerating schema.ts.
#   2. Brings up starter/ + starter/web/ on the testkit stand-ins (Postgres + Redis) with
#      infra2_sdk.auth mounted at /api/auth in a temporary copy outside the repo.
#   3. Playwright browser journey against http://localhost:<web_port>:
#      anonymous POST /api/items is 401 -> register -> sign in -> authenticated POST /api/items
#      (persists across reload and renders in UI) -> sign out -> POST /api/items is 401.
#   4. Browser telemetry check: verifies at least 1 trace from starter-web lands in otlp-signals
#      and at least 1 screen_view event lands in the testkit openpanel receiver.
#   5. Forged X-Forwarded-For check through web (/api/auth/login): 10 failed logins with distinct
#      forged X-Forwarded-For headers return 400, the 11th returns 429 with Retry-After, and a
#      different email still returns 400.
#
# Usage: scripts/starter_web_check.sh <path of one infra2_sdk wheel>
# Env:   PLAYWRIGHT_PYTHON (default: python3)
set -euo pipefail

[ "$#" -eq 1 ] || { echo "usage: starter_web_check.sh <path of one infra2_sdk wheel>" >&2; exit 2; }
wheel_arg="$1"
test -f "$wheel_arg" || { echo "::error::wheel $wheel_arg does not exist"; exit 1; }
wheel="$(cd "$(dirname "$wheel_arg")" && pwd)/$(basename "$wheel_arg")"
repo="$(cd "$(dirname "$0")/.." && pwd)"
playwright_py="${PLAYWRIGHT_PYTHON:-python3}"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  runtime=docker
elif command -v podman >/dev/null 2>&1; then
  runtime=podman
else
  echo "neither a running docker daemon nor podman is available" >&2
  exit 1
fi

"$playwright_py" -c "import playwright" >/dev/null 2>&1 || {
  echo "::error::playwright not importable via $playwright_py (set PLAYWRIGHT_PYTHON)"
  exit 1
}

name="starter-web-$$"
work="$(mktemp -d)"
app="$work/new-app"
compose() { (cd "$app" && "$runtime" compose --project-name "$name" -f compose.yaml -f web/compose.yaml "$@"); }
cleanup() {
  if [ -f "$work/template.yaml" ] && [ -d "$app" ]; then
    compose --profile openpanel --profile llm --profile prefect down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  "$runtime" rmi -f "$name-app" "$name-web" "$name-sdk" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
case "$work" in
  "$repo"/*) echo "::error::the copy must live outside the repository"; exit 1 ;;
esac

fail() {
  echo "::error::$1"
  if [ -f "$work/template.yaml" ] && [ -d "$app" ]; then
    compose --profile openpanel logs --tail 50 check app web otlp otlp-signals openpanel || true
  fi
  exit 1
}

echo "::group::copy starter/ (with web/) and point SDK at $(basename "$wheel")"
mkdir -p "$app/vendor"
tar -C "$repo/starter" \
  --exclude='node_modules' \
  --exclude='.next' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='.ruff_cache' \
  --exclude='*.tsbuildinfo' \
  -cf - . | tar -C "$app" -xf -
cp "$wheel" "$app/vendor/"

python3 - "$app" "$(basename "$wheel")" <<'PY'
import re
import sys
from pathlib import Path

app, wheel = Path(sys.argv[1]), sys.argv[2]

pyproject = app / "pyproject.toml"
text = pyproject.read_text(encoding="utf-8")
pattern = r'"infra2-sdk\[([^\]]*)\] @ [^"]+"'
assert len(re.findall(pattern, text)) == 1, "starter/pyproject.toml: one infra2-sdk URL dependency"
text = re.sub(pattern, r'"infra2-sdk[\1,auth]"', text)
pyproject.write_text(
    text + f'\n[tool.uv.sources]\ninfra2-sdk = {{ path = "vendor/{wheel}" }}\n',
    encoding="utf-8",
)

dockerfile = app / "Dockerfile"
text = dockerfile.read_text(encoding="utf-8")
anchor = "COPY pyproject.toml uv.lock ./"
assert text.count(anchor) == 1, "starter/Dockerfile: one COPY of pyproject.toml and uv.lock"
dockerfile.write_text(text.replace(anchor, "COPY vendor ./vendor\n" + anchor), encoding="utf-8")

compose = app / "compose.yaml"
pattern = r"oci://ghcr\.io/wangzitian0/infra2-testkit-app:v[0-9.]+"
text, found = re.subn(pattern, "../template.yaml", compose.read_text(encoding="utf-8"))
assert found == 1, "starter/compose.yaml: one include of the published App template"
compose.write_text(text, encoding="utf-8")
PY
echo "::endgroup::"

echo "::group::uv lock and sync (with auth extra)"
(
  cd "$app"
  uv lock
  uv sync --locked --no-dev
)
echo "::endgroup::"

echo "::group::install web dependencies and verify OpenAPI schema drift counter-example"
(
  cd "$app/web"
  npm ci --no-audit --no-fund
  OPENAPI_PYTHON="$app/.venv/bin/python" OPENAPI_APP_DIR="$app" npm run types:check
  npm run lint
  npm run typecheck
  npm test
  npm run build
)

# Counter-example: a TypeScript error must make `npm run typecheck` fail.
tc_probe="$app/web/src/__typecheck_probe__.ts"
printf 'export const broken: number = "not-a-number";\n' >"$tc_probe"
tc_rc=0
(cd "$app/web" && npm run typecheck) >"$work/typecheck_probe.out" 2>&1 || tc_rc=$?
rm -f "$tc_probe"
if [ "$tc_rc" -eq 0 ]; then
  cat "$work/typecheck_probe.out"
  fail "npm run typecheck passed despite intentional type error"
fi
echo "typecheck counter-example: failed as expected (exit $tc_rc)"

# Mount infra2_sdk.auth at /api/auth and add the users table migration in the temp copy only.
python3 - "$app" <<'PY'
from pathlib import Path
import sys

app = Path(sys.argv[1])
app_py = app / "app.py"
source = app_py.read_text(encoding="utf-8")
anchor = "\ndef main() -> None:\n"
assert source.count(anchor) == 1, "starter/app.py: one def main() anchor"
auth_block = """
import os  # noqa: E402
from typing import Annotated  # noqa: E402

from fastapi import Depends  # noqa: E402
from infra2_sdk.auth import Auth, AuthUser  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

auth = Auth(
    postgres=get_db,
    redis_url=lambda: os.environ.get("REDIS_URL", ""),
    key_prefix=lambda: "starter-web:auth:",
)
app.include_router(auth.router, prefix="/api/auth")


class ItemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)


@app.post("/api/items", status_code=201)
async def create_item(
    payload: ItemCreate,
    _user: Annotated[AuthUser, Depends(auth.current_user)],
) -> dict[str, object]:
    from sqlalchemy import insert

    from schema import ITEMS

    async with get_db().async_session() as session, session.begin():
        result = await session.execute(
            insert(ITEMS).values(title=payload.title).returning(ITEMS.c.id, ITEMS.c.title)
        )
        row = result.one()
    return {"id": row[0], "title": row[1]}
"""
# Insert before `def main()` / `if __name__ == "__main__":` so `python app.py` mounts /api/auth.
app_py.write_text(source.replace(anchor, auth_block + anchor), encoding="utf-8")

schema_py = app / "schema.py"
schema_src = schema_py.read_text(encoding="utf-8")
schema_py.write_text(
    schema_src
    + """
from infra2_sdk.auth import Auth  # noqa: E402

for _auth_table in Auth.metadata.sorted_tables:
    _auth_table.to_metadata(METADATA)
""",
    encoding="utf-8",
)

migration = app / "migrations" / "versions" / "0002_users.py"
migration.write_text(
    '''"""Add auth tables from Auth.metadata.

Revision ID: 0002_users
Revises: 0001_items
"""

from __future__ import annotations

from alembic import op
from infra2_sdk.auth import Auth

revision = "0002_users"
down_revision = "0001_items"
branch_labels = None
depends_on = None


def upgrade() -> None:
    Auth.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Auth.metadata.drop_all(bind=op.get_bind())
''',
    encoding="utf-8",
)
PY

# Counter-example: routes changed (/api/auth/* added) without regenerating schema.ts must fail.
drift_rc=0
OPENAPI_PYTHON="$app/.venv/bin/python" OPENAPI_APP_DIR="$app" \
  sh "$app/web/scripts/check_types.sh" --check >"$work/drift.out" 2>&1 || drift_rc=$?
if [ "$drift_rc" -eq 0 ]; then
  cat "$work/drift.out"
  fail "OpenAPI drift check passed despite unregenerated /api/auth/* routes"
fi
grep -q "out of date" "$work/drift.out" || {
  cat "$work/drift.out"
  fail "OpenAPI drift check failed without expected out-of-date message"
}
echo "OpenAPI drift counter-example: failed as expected (exit $drift_rc)"

(
  cd "$app/web"
  OPENAPI_PYTHON="$app/.venv/bin/python" OPENAPI_APP_DIR="$app" npm run types
  OPENAPI_PYTHON="$app/.venv/bin/python" OPENAPI_APP_DIR="$app" npm run types:check
  npm run typecheck
  npm run lint
)
echo "::endgroup::"

echo "::group::build SDK image and start starter + web stack"
mkdir -p "$work/sdk/dist"
cp "$repo/pyproject.toml" "$repo/uv.lock" "$work/sdk/"
cp "$wheel" "$work/sdk/dist/"
"$runtime" build -t "$name-sdk" -f "$repo/testkit.Dockerfile" "$work/sdk"
"$repo/scripts/testkit_template.sh" "$repo/src/infra2_sdk/data/testkit.yaml" "$name-sdk" \
  >"$work/template.yaml"

for port in POSTGRES REDIS OTLP_GRPC OTLP_SIGNALS LLM PREFECT APP; do
  export "TESTKIT_${port}_PORT=0"
done
free_port() {
  python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'
}
TESTKIT_S3_PORT="$(free_port)"
TESTKIT_OTLP_PORT="$(free_port)"
TESTKIT_OPENPANEL_PORT="$(free_port)"
export TESTKIT_S3_PORT TESTKIT_OTLP_PORT TESTKIT_OPENPANEL_PORT
export NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT="http://127.0.0.1:${TESTKIT_OTLP_PORT}"
export NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT="local_test"
export NEXT_PUBLIC_GIT_SHA="0000000"
export OPENPANEL_CLIENT_ID="testkit-client"
export OPENPANEL_API_URL="http://127.0.0.1:${TESTKIT_OPENPANEL_PORT}"
export OPENPANEL_ENVIRONMENT="local_test"
export OTEL_SERVICE_NAME="starter-web"
export WEB_PORT=0

compose --profile openpanel up --build --wait || fail "compose up --build --wait failed"
web_port="$(compose port web 3000)"
web_port="${web_port##*:}"
otlp_signals_port="$(compose port otlp-signals 4319)"
otlp_signals_port="${otlp_signals_port##*:}"
openpanel_port="$(compose port openpanel 4400)"
openpanel_port="${openpanel_port##*:}"
[ -n "$web_port" ] || fail "no host port for the web container"
[ -n "$otlp_signals_port" ] || fail "no host port for the otlp-signals container"
[ -n "$openpanel_port" ] || fail "no host port for the openpanel container"
base_url="http://localhost:${web_port}"
app_port="$(compose port app 8000)"
app_port="${app_port##*:}"
[ -n "$app_port" ] || fail "no host port for the app container"
app_url="http://127.0.0.1:${app_port}"
echo "web listening at $base_url (app=$app_port otlp-signals=$otlp_signals_port openpanel=$openpanel_port)"
echo "::endgroup::"

echo "::group::verify app image refuses startup when WEBHOOK_SECRET missing in production"
app_container="$(compose ps -q app)"
pg_container="$(compose ps -q postgres)"
app_image="$("$runtime" inspect --format '{{.Image}}' "$app_container")"
compose_net="$("$runtime" inspect --format '{{range $k, $_ := .NetworkSettings.Networks}}{{$k}} {{end}}' "$pg_container" | awk '{print $1}')"
fresh_db="assert_check_$$"
compose exec -T postgres psql -U testkit -d testkit -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${fresh_db};" >/dev/null
drop_fresh_db() {
  compose exec -T postgres psql -U testkit -d testkit -c "DROP DATABASE IF EXISTS ${fresh_db};" >/dev/null 2>&1 || true
}
assert_rc=0
"$runtime" run --rm --network "$compose_net" \
  -e ENVIRONMENT=production \
  -e "DATABASE_URL=postgresql://testkit:testkit-postgres@postgres:5432/${fresh_db}" \
  "$app_image" >"$work/assert_env.out" 2>&1 || assert_rc=$?
table_count="$(compose exec -T postgres psql -U testkit -d "$fresh_db" -tAc "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';" | tr -d '[:space:]')"
drop_fresh_db
if [ "$assert_rc" -eq 0 ]; then
  cat "$work/assert_env.out"
  fail "app image started in production without WEBHOOK_SECRET"
fi
grep -q "WEBHOOK_SECRET" "$work/assert_env.out" || {
  cat "$work/assert_env.out"
  fail "app image failure without WEBHOOK_SECRET did not name WEBHOOK_SECRET"
}
[ "$table_count" = "0" ] || fail "expected 0 tables in ${fresh_db} after failed env assert, found ${table_count}"
echo "env assert check: failed before migrations (exit ${assert_rc}), named WEBHOOK_SECRET, 0 tables created"
echo "::endgroup::"

echo "::group::Playwright browser E2E (register -> sign in -> items -> sign out)"
"$playwright_py" - "$base_url" <<'PY' || fail "Playwright E2E failed"
import sys
from playwright.sync_api import sync_playwright

base_url = sys.argv[1]
page_errors: list[str] = []

with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page()
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    page.goto(base_url, wait_until="networkidle")
    page.get_by_text("No items yet.").wait_for(timeout=10000)
    page.get_by_role("link", name="Register").wait_for(timeout=10000)

    # Unauthenticated write must be rejected
    anon_status = page.evaluate(
        """async () => {
            const resp = await fetch("/api/items", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: "Anon" }),
            });
            return resp.status;
        }"""
    )
    assert anon_status == 401, f"expected anonymous POST /api/items 401, got {anon_status}"

    # Register
    page.get_by_role("link", name="Register").click()
    page.get_by_label("Display name").fill("Alice")
    page.get_by_label("Email").fill("alice@example.com")
    page.get_by_label("Password").fill("StrongPass123!")
    page.get_by_role("button", name="Create account").click()
    page.wait_for_url(f"{base_url}/login", timeout=15000)

    # Sign in
    page.get_by_label("Email").fill("alice@example.com")
    page.get_by_label("Password").fill("StrongPass123!")
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(f"{base_url}/", timeout=15000)
    page.get_by_text("Alice").wait_for(timeout=10000)
    page.get_by_role("button", name="Sign out").wait_for(timeout=10000)

    # Authenticated write via session cookie persists across reload and renders in UI
    created = page.evaluate(
        """async () => {
            const resp = await fetch("/api/items", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: "Hello Web" }),
            });
            return { status: resp.status, body: await resp.json() };
        }"""
    )
    assert created["status"] == 201, f"expected authenticated POST /api/items 201, got {created}"
    assert created["body"]["title"] == "Hello Web", created
    page.reload(wait_until="networkidle")
    page.get_by_text("Alice").wait_for(timeout=10000)
    page.get_by_text("Hello Web").wait_for(timeout=10000)

    # Sign out
    page.get_by_role("button", name="Sign out").click()
    page.get_by_role("link", name="Sign in").wait_for(timeout=10000)

    # Signed-out write must be rejected again
    signed_out_status = page.evaluate(
        """async () => {
            const resp = await fetch("/api/items", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ title: "After Logout" }),
            });
            return resp.status;
        }"""
    )
    assert signed_out_status == 401, (
        f"expected signed-out POST /api/items 401, got {signed_out_status}"
    )

    browser.close()

assert not page_errors, f"unexpected page errors: {page_errors}"
print("Playwright E2E: register -> sign in -> item -> reload -> sign out passed")
PY
echo "::endgroup::"

echo "::group::verify browser trace in otlp-signals and event in openpanel"
python3 - "http://127.0.0.1:${otlp_signals_port}" "http://127.0.0.1:${openpanel_port}" <<'PY' || fail "browser telemetry check failed"
import json
import sys
import time
import urllib.request

signals_url, openpanel_url = sys.argv[1], sys.argv[2]
deadline = time.monotonic() + 15.0
last_signals = {}
last_received = {}

while time.monotonic() < deadline:
    with urllib.request.urlopen(f"{signals_url}/signals", timeout=5) as resp:
        last_signals = json.loads(resp.read())
    with urllib.request.urlopen(f"{openpanel_url}/received", timeout=5) as resp:
        last_received = json.loads(resp.read())

    has_trace = "traces" in last_signals.get("starter-web", [])
    accepted = last_received.get("accepted", [])
    has_event = any(
        entry.get("body", {}).get("type") == "track"
        and entry.get("body", {}).get("payload", {}).get("name") == "screen_view"
        for entry in accepted
    )
    if has_trace and has_event:
        refused = last_received.get("refused", [])
        assert not refused, f"openpanel refused requests: {refused}"
        print(f"browser telemetry verified: otlp-signals={last_signals} openpanel_accepted={len(accepted)}")
        sys.exit(0)
    time.sleep(0.5)

raise AssertionError(
    f"timed out waiting for browser telemetry: otlp-signals={last_signals} openpanel={last_received}"
)
PY
echo "::endgroup::"

echo "::group::forged X-Forwarded-For rate-limit check through web proxy"
for i in $(seq 1 10); do
  code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
    -X POST "${base_url}/api/auth/login" \
    -H "X-Forwarded-For: 203.0.113.${i}" \
    -H "Content-Type: application/x-www-form-urlencoded" \
    --data "username=ratelimit@example.com&password=wrongpassword" || true)"
  [ "$code" = "400" ] || fail "attempt ${i} expected HTTP 400, got ${code}"
done

headers_file="$work/429.headers"
code="$(curl -sS --max-time 10 -D "$headers_file" -o /dev/null -w '%{http_code}' \
  -X POST "${base_url}/api/auth/login" \
  -H "X-Forwarded-For: 203.0.113.11" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data "username=ratelimit@example.com&password=wrongpassword" || true)"
[ "$code" = "429" ] || fail "attempt 11 with forged X-Forwarded-For expected HTTP 429, got ${code}"
grep -iq '^retry-after:' "$headers_file" || fail "HTTP 429 response missing Retry-After header"

other_code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
  -X POST "${base_url}/api/auth/login" \
  -H "X-Forwarded-For: 203.0.113.12" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data "username=other@example.com&password=wrongpassword" || true)"
[ "$other_code" = "400" ] || fail "different email expected HTTP 400, got ${other_code}"
echo "forged X-Forwarded-For check through web: 10x400 then 429 (+Retry-After), other email 400"

# Direct to app: app trusts FORWARDED_ALLOW_IPS=web, so host-gateway requests with forged XFF still hit 429.
for i in $(seq 1 10); do
  code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
    -X POST "${app_url}/api/auth/login" \
    -H "X-Forwarded-For: 198.51.100.${i}" \
    -H "Content-Type: application/x-www-form-urlencoded" \
    --data "username=direct-rl@example.com&password=wrongpassword" || true)"
  [ "$code" = "400" ] || fail "direct app attempt ${i} expected HTTP 400, got ${code}"
done
direct_code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
  -X POST "${app_url}/api/auth/login" \
  -H "X-Forwarded-For: 198.51.100.11" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data "username=direct-rl@example.com&password=wrongpassword" || true)"
[ "$direct_code" = "429" ] || fail "direct app attempt 11 with forged X-Forwarded-For expected HTTP 429, got ${direct_code}"
echo "forged X-Forwarded-For check direct to app: 10x400 then 429"

# Trusted proxy mode: WEB_FORWARDED_ALLOW_IPS=* separates rate-limit buckets by client X-Forwarded-For.
WEB_FORWARDED_ALLOW_IPS="*" compose --profile openpanel up -d --no-build --wait web \
  || fail "recreating web with WEB_FORWARDED_ALLOW_IPS=* failed"
web_port_trusted="$(compose port web 3000)"
web_port_trusted="${web_port_trusted##*:}"
[ -n "$web_port_trusted" ] || fail "no host port for recreated web container"
trusted_url="http://localhost:${web_port_trusted}"

for i in $(seq 1 10); do
  code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
    -X POST "${trusted_url}/api/auth/login" \
    -H "X-Forwarded-For: 198.51.100.10" \
    -H "Content-Type: application/x-www-form-urlencoded" \
    --data "username=xff-split@example.com&password=wrongpassword" || true)"
  [ "$code" = "400" ] || fail "trusted proxy address A attempt ${i} expected HTTP 400, got ${code}"
done
addr_a_code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
  -X POST "${trusted_url}/api/auth/login" \
  -H "X-Forwarded-For: 198.51.100.10" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data "username=xff-split@example.com&password=wrongpassword" || true)"
[ "$addr_a_code" = "429" ] || fail "trusted proxy address A attempt 11 expected HTTP 429, got ${addr_a_code}"

addr_b_code="$(curl -sS --max-time 10 -o /dev/null -w '%{http_code}' \
  -X POST "${trusted_url}/api/auth/login" \
  -H "X-Forwarded-For: 203.0.113.20" \
  -H "Content-Type: application/x-www-form-urlencoded" \
  --data "username=xff-split@example.com&password=wrongpassword" || true)"
[ "$addr_b_code" = "400" ] || fail "trusted proxy address B same email expected HTTP 400, got ${addr_b_code}"
echo "trusted proxy WEB_FORWARDED_ALLOW_IPS=* check: address A 10x400 then 429, address B same email 400"
echo "::endgroup::"

echo "starter-web: passed"

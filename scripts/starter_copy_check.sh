#!/usr/bin/env bash
# Copy starter/ out of the repository as a team does, then show that the copy works (#413 slice S6):
# lock it against the wheel of this run, bring it up with its compose.yaml (with the App template
# of this tree in place of the published one), read both health routes, and make a second Alembic
# revision. Any failed step fails the script.
# Usage: scripts/starter_copy_check.sh <wheel of this run>
set -euo pipefail

[ "$#" -eq 1 ] || { echo "usage: starter_copy_check.sh <path of one infra2_sdk wheel>" >&2; exit 2; }
wheel_arg="$1"
test -f "$wheel_arg" || { echo "::error::wheel $wheel_arg does not exist"; exit 1; }
wheel="$(cd "$(dirname "$wheel_arg")" && pwd)/$(basename "$wheel_arg")"
repo="$(cd "$(dirname "$0")/.." && pwd)"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  runtime=docker
elif command -v podman >/dev/null 2>&1; then
  runtime=podman
else
  echo "neither a running docker daemon nor podman is available" >&2
  exit 1
fi

name="starter-copy-$$"
sbx_id="sc-${$}"
work="$(mktemp -d)"
app="$work/new-app"
compose() { (cd "$app" && "$runtime" compose --project-name "infra2-sandbox-${sbx_id}" "$@"); }
cleanup() {
  if [ -d "$app/.venv" ]; then
    (cd "$app" && uv run --no-sync python -m infra2_sdk.testkit sandbox down --id "$sbx_id" >/dev/null 2>&1 || true)
  fi
  if [ -d "$app" ] && [ -f "$app/compose.prod.yaml" ]; then
    (cd "$app" && "$runtime" compose --project-name "${name}-prod" -f compose.prod.yaml --profile tls down --volumes --remove-orphans >/dev/null 2>&1 || true)
  fi
  "$runtime" rmi -f "infra2-sandbox-${sbx_id}-app" "$name-sdk" "${name}-prod-app" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
case "$work" in
  "$repo"/*) echo "::error::the copy must live outside the repository"; exit 1 ;;
esac

echo "::group::copy starter/ (without optional web/) and point its SDK dependency at $(basename "$wheel")"
mkdir -p "$app/vendor"
cp -R "$repo/starter/." "$app/"
rm -rf "$app/web"
find "$app" -name __pycache__ -prune -exec rm -rf {} +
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
text = re.sub(pattern, r'"infra2-sdk[\1]"', text)
pyproject.write_text(
    text + f'\n[tool.uv.sources]\ninfra2-sdk = {{ path = "vendor/{wheel}" }}\n', encoding="utf-8"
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

echo "::group::uv lock and sync"
(cd "$app" && uv lock && uv sync --locked --no-dev)
echo "::endgroup::"

echo "::group::the SDK image and the App template of this tree"
mkdir -p "$work/sdk/dist"
cp "$repo/pyproject.toml" "$repo/uv.lock" "$work/sdk/"
cp "$wheel" "$work/sdk/dist/"
"$runtime" build -t "$name-sdk" -f "$repo/testkit.Dockerfile" "$work/sdk"
"$repo/scripts/testkit_template.sh" "$repo/src/infra2_sdk/data/testkit.yaml" "$name-sdk" \
  >"$work/template.yaml"
echo "::endgroup::"

fail() {
  echo "::error::$1"
  compose logs --tail 40 check app || true
  exit 1
}

echo "::group::sandbox up --id ${sbx_id} --json"
(
  cd "$app" && uv run --no-sync python -m infra2_sdk.testkit sandbox up \
    --id "$sbx_id" --ttl 15m --json >"$work/sbx.json"
) || fail "sandbox up failed"
cat "$work/sbx.json"
compose logs --no-log-prefix check
running_services="$(compose ps --services)"
for optional in openpanel llm prefect; do
  if printf '%s\n' "$running_services" | grep -qx "$optional"; then
    fail "default sandbox up started optional stand-in '$optional'"
  fi
done
port="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["TESTKIT_APP_PORT"])' "$work/sbx.json")"
[ -n "$port" ] || fail "no host port for the App container"
(cd "$app" && uv run --no-sync python -m infra2_sdk.testkit sandbox check --id "$sbx_id") \
  || fail "sandbox check failed"
echo "::endgroup::"

for route in /health /api/health; do
  code="$(curl -sS --max-time 10 -o "$work/body.json" -w '%{http_code}' "http://127.0.0.1:${port}${route}" || true)"
  [ "$code" = 200 ] || fail "GET $route gave HTTP $code, not 200"
  status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status"))' "$work/body.json")"
  [ "$status" = healthy ] || fail "GET $route body status is '$status', not 'healthy': $(cat "$work/body.json")"
  echo "GET $route: HTTP 200, status healthy"
done
items="$(curl -sS --max-time 10 "http://127.0.0.1:${port}/api/items" || true)"
[ "$items" = "[]" ] || fail "GET /api/items gave '$items', not []: the migration did not run"
echo "GET /api/items: []"
(cd "$app" && uv run --no-sync python -m infra2_sdk.testkit sandbox down --id "$sbx_id")

echo "::group::a third Alembic revision"
(
  cd "$app"
  uv run --no-sync alembic -c alembic.ini revision -m "third revision"
  count="$(find migrations/versions -name '*.py' | wc -l | tr -d ' ')"
  [ "$count" = 3 ] || { echo "::error::migrations/versions holds $count revisions, not 3"; exit 1; }
  uv run --no-sync python -m py_compile migrations/versions/*.py
  heads="$(uv run --no-sync alembic -c alembic.ini heads | wc -l | tr -d ' ')"
  [ "$heads" = 1 ] || { echo "::error::alembic has $heads heads, not 1"; exit 1; }
)
echo "::endgroup::"

echo "::group::compose.prod.yaml with only manifest variables"
prod_project="${name}-prod"
prod_app_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
prod_tls_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
prod_env_base=(
  "ENVIRONMENT=production"
  "DATABASE_URL=postgresql://starter:prod-pg-pass@postgres:5432/starter"
  "REDIS_URL=redis://:prod-redis-pass@redis:6379/0"
  "WEBHOOK_SECRET=prod-webhook-secret"
  "AUTH_TOKEN_SECRET=prod-auth-token-secret-at-least-32-chars-long"
  "APP_PUBLIC_URL=https://starter.internal:${prod_tls_port}"
  "PORT=${prod_app_port}"
)
# Confirm every variable passed to compose.prod.yaml is declared in env.manifest.json.
python3 - "$app/env.manifest.json" "${prod_env_base[@]}" <<'PY'
import json, sys
declared = {f["env"] for f in json.load(open(sys.argv[1], encoding="utf-8"))["fields"]}
passed = {item.split("=", 1)[0] for item in sys.argv[2:]}
extra = sorted(passed - declared)
if extra:
    raise SystemExit(f"compose.prod.yaml test passed undeclared env vars: {extra}")
PY
# Removing any one required variable must fail non-zero and name that variable.
required_vars="$(python3 - "$app/env.manifest.json" <<'PY'
import json, sys
data = json.load(open(sys.argv[1], encoding="utf-8"))
names = [
    f["env"]
    for f in data["fields"]
    if f["required"] or "production" in f["required_in"]
]
if "ENVIRONMENT" not in names:
    names.append("ENVIRONMENT")
print("\n".join(sorted(set(names))))
PY
)"
for req_var in $required_vars; do
  filtered=()
  for kv in "${prod_env_base[@]}"; do
    [ "${kv%%=*}" = "$req_var" ] || filtered+=("$kv")
  done
  miss_rc=0
  (cd "$app" && env -i PATH="$PATH" HOME="$HOME" DOCKER_HOST="${DOCKER_HOST:-}" "${filtered[@]}" \
    "$runtime" compose --project-name "${prod_project}-miss" -f compose.prod.yaml config >/dev/null 2>"$work/miss.err") || miss_rc=$?
  [ "$miss_rc" -ne 0 ] || fail "compose.prod.yaml succeeded without required variable $req_var"
  grep -q "$req_var" "$work/miss.err" || fail "compose.prod.yaml missing-$req_var error did not name $req_var: $(cat "$work/miss.err")"
  echo "missing $req_var: failed as expected (exit $miss_rc)"
done

cat >"$work/prod.tls.override.yaml" <<YAML
services:
  tls:
    ports: !override
      - "127.0.0.1:${prod_tls_port}:443"
YAML
prod_compose() {
  (cd "$app" && env -i PATH="$PATH" HOME="$HOME" DOCKER_HOST="${DOCKER_HOST:-}" "${prod_env_base[@]}" \
    "$runtime" compose --project-name "$prod_project" -f compose.prod.yaml -f "$work/prod.tls.override.yaml" "$@")
}
prod_compose --profile tls up -d --build --wait || {
  prod_compose --profile tls logs --tail 50 app postgres redis tls || true
  fail "compose.prod.yaml --profile tls up failed"
}
prod_health="$(curl -sS --max-time 10 -o "$work/prod_health.json" -w '%{http_code}' "http://127.0.0.1:${prod_app_port}/health" || true)"
[ "$prod_health" = 200 ] || fail "prod GET /health gave HTTP $prod_health"
prod_status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status"))' "$work/prod_health.json")"
[ "$prod_status" = healthy ] || fail "prod GET /health status is '$prod_status'"
prod_items="$(curl -sS --max-time 10 "http://127.0.0.1:${prod_app_port}/api/items" || true)"
[ "$prod_items" = "[]" ] || fail "prod GET /api/items gave '$prod_items', not []"

# Verify register/login/me/items through TLS on non-localhost name starter.internal.
caddy_ca="$work/caddy-root.crt"
for _ in $(seq 1 30); do
  if prod_compose --profile tls cp tls:/data/caddy/pki/authorities/local/root.crt "$caddy_ca" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done
[ -s "$caddy_ca" ] || fail "could not read Caddy internal root CA from tls container"
tls_base="https://starter.internal:${prod_tls_port}"
tls_curl() { curl -sS --max-time 10 --cacert "$caddy_ca" --resolve "starter.internal:${prod_tls_port}:127.0.0.1" "$@"; }

reg_code="$(tls_curl -o "$work/reg.json" -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
  -d '{"email":"prod@example.com","password":"StrongPassword123!","display_name":"Prod"}' \
  "${tls_base}/api/auth/register" || true)"
[ "$reg_code" = 201 ] || fail "prod TLS register gave HTTP $reg_code: $(cat "$work/reg.json")"

jar="$work/prod.cookies"
login_code="$(tls_curl -c "$jar" -o /dev/null -w '%{http_code}' -X POST \
  -H "Origin: ${tls_base}" \
  -H 'Content-Type: application/x-www-form-urlencoded' \
  --data 'username=prod@example.com&password=StrongPassword123!' \
  "${tls_base}/api/auth/login" || true)"
[ "$login_code" -ge 200 ] && [ "$login_code" -lt 300 ] || fail "prod TLS login gave HTTP $login_code"

me_unauth="$(tls_curl -o /dev/null -w '%{http_code}' "${tls_base}/api/auth/me" || true)"
[ "$me_unauth" = 401 ] || fail "prod TLS GET /api/auth/me without cookie gave HTTP $me_unauth, not 401"
me_auth="$(tls_curl -b "$jar" -o "$work/me.json" -w '%{http_code}' "${tls_base}/api/auth/me" || true)"
[ "$me_auth" = 200 ] || fail "prod TLS GET /api/auth/me with cookie gave HTTP $me_auth, not 200"

item_unauth="$(tls_curl -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"title":"anon"}' "${tls_base}/api/items" || true)"
[ "$item_unauth" = 401 ] || fail "prod TLS anonymous POST /api/items gave HTTP $item_unauth, not 401"
item_auth="$(tls_curl -b "$jar" -o "$work/item.json" -w '%{http_code}' -X POST -H "Origin: ${tls_base}" -H 'Content-Type: application/json' -d '{"title":"prod-item"}' "${tls_base}/api/items" || true)"
[ "$item_auth" = 201 ] || fail "prod TLS authenticated POST /api/items gave HTTP $item_auth: $(cat "$work/item.json")"
echo "compose.prod.yaml TLS check: /health 200 healthy, register 201, login $login_code, /api/auth/me 200/401, POST /api/items 201/401"
prod_compose --profile tls down --volumes --remove-orphans >/dev/null 2>&1 || true
echo "::endgroup::"
echo "starter-copy: passed"

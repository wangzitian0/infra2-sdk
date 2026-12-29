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
work="$(mktemp -d)"
app="$work/new-app"
compose() { (cd "$app" && "$runtime" compose --project-name "$name" "$@"); }
cleanup() {
  [ ! -f "$work/template.yaml" ] || compose --profile openpanel --profile llm --profile prefect down --volumes >/dev/null 2>&1 || true
  "$runtime" rmi -f "$name-app" "$name-sdk" >/dev/null 2>&1 || true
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

echo "::group::uv lock"
(cd "$app" && uv lock)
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

echo "::group::up --build --wait"
# Free host ports: a stack of this machine does not stop the check. The S3 port is also part of
# S3_PUBLIC_ENDPOINT, where 0 is no port, so it gets a number.
for port in POSTGRES REDIS OTLP OTLP_GRPC OTLP_SIGNALS OPENPANEL LLM PREFECT APP; do
  export "TESTKIT_${port}_PORT=0"
done
TESTKIT_S3_PORT="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
export TESTKIT_S3_PORT
compose up --build --wait || fail "up --build --wait failed"
compose logs --no-log-prefix check
running_services="$(compose ps --services)"
for optional in openpanel llm prefect; do
  if printf '%s\n' "$running_services" | grep -qx "$optional"; then
    fail "default up started optional stand-in '$optional'"
  fi
done
port="$(compose port app 8000)"
port="${port##*:}"
[ -n "$port" ] || fail "no host port for the App container"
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

echo "::group::a second Alembic revision"
(
  cd "$app"
  uv sync --locked --no-dev
  uv run --no-sync alembic -c alembic.ini revision -m "second revision"
  count="$(find migrations/versions -name '*.py' | wc -l | tr -d ' ')"
  [ "$count" = 2 ] || { echo "::error::migrations/versions holds $count revisions, not 2"; exit 1; }
  uv run --no-sync python -m py_compile migrations/versions/*.py
  heads="$(uv run --no-sync alembic -c alembic.ini heads | wc -l | tr -d ' ')"
  [ "$heads" = 1 ] || { echo "::error::alembic has $heads heads, not 1"; exit 1; }
)
echo "::endgroup::"
echo "starter-copy: passed"

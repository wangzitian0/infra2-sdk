#!/usr/bin/env bash
# Copy starter/ out of the repository as a team does, then show that the copy works (#413 slice S6):
# lock it against the wheel of this run, build its image, start it with PostgreSQL, read both
# health routes, and make a second Alembic revision. Any failed step fails the script.
# Usage: scripts/starter_copy_check.sh <wheel of this run>
set -euo pipefail

wheel_arg="${1:?usage: starter_copy_check.sh <path of the infra2_sdk wheel>}"
test -f "$wheel_arg" || { echo "::error::wheel $wheel_arg does not exist"; exit 1; }
wheel="$(cd "$(dirname "$wheel_arg")" && pwd)/$(basename "$wheel_arg")"
repo="$(cd "$(dirname "$0")/.." && pwd)"
port="${STARTER_COPY_PORT:-18080}"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  runtime=docker
elif command -v podman >/dev/null 2>&1; then
  runtime=podman
else
  echo "neither a running docker daemon nor podman is available" >&2
  exit 1
fi

work="$(mktemp -d)"
case "$work" in
  "$repo"/*) echo "::error::the copy must live outside the repository"; exit 1 ;;
esac
app="$work/new-app"
name="starter-copy-$$"
cleanup() {
  "$runtime" rm -f "$name-app" "$name-db" >/dev/null 2>&1 || true
  "$runtime" network rm "$name" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

echo "::group::copy starter/ and point its SDK dependency at $(basename "$wheel")"
mkdir -p "$app/vendor"
cp -R "$repo/starter/." "$app/"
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
PY
echo "::endgroup::"

echo "::group::uv lock and build the image"
(cd "$app" && uv lock)
"$runtime" build -t "$name:img" "$app"
echo "::endgroup::"

echo "::group::start the image with PostgreSQL"
"$runtime" network create "$name" >/dev/null
"$runtime" run -d --name "$name-db" --network "$name" --network-alias db \
  -e POSTGRES_USER=app -e POSTGRES_PASSWORD=starter-copy-check -e POSTGRES_DB=app \
  docker.io/library/postgres:16-alpine >/dev/null
for _ in $(seq 1 60); do
  "$runtime" exec "$name-db" pg_isready -U app -d app >/dev/null 2>&1 && break
  sleep 1
done
"$runtime" exec "$name-db" pg_isready -U app -d app
"$runtime" run -d --name "$name-app" --network "$name" -p "127.0.0.1:${port}:8000" \
  -e ENVIRONMENT=local_dev \
  -e DATABASE_URL=postgresql://app:starter-copy-check@db:5432/app \
  "$name:img" >/dev/null
echo "::endgroup::"

fail() {
  echo "::error::$1"
  "$runtime" logs "$name-app" 2>&1 | tail -n 40 || true
  exit 1
}

for _ in $(seq 1 90); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${port}/health" || true)" = 200 ] && break
  sleep 1
done
for route in /health /api/health; do
  code="$(curl -sS -o "$work/body.json" -w '%{http_code}' "http://127.0.0.1:${port}${route}" || true)"
  [ "$code" = 200 ] || fail "GET $route gave HTTP $code, not 200"
  status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status"))' "$work/body.json")"
  [ "$status" = healthy ] || fail "GET $route body status is '$status', not 'healthy': $(cat "$work/body.json")"
  echo "GET $route: HTTP 200, status healthy"
done
items="$(curl -sS "http://127.0.0.1:${port}/api/items" || true)"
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

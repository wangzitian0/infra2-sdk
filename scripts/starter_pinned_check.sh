#!/usr/bin/env bash
# Copy starter/ out of the repository and verify that it builds its image and serves /api/items
# using the SDK version and workflow tags it pins (#560).
# On a release PR where the pinned tag does not exist on the remote yet, exit 0 and rely on
# starter_copy_check.sh (which exercises the wheel of the run).
# Usage: scripts/starter_pinned_check.sh
set -euo pipefail

[ "$#" -eq 0 ] || { echo "usage: starter_pinned_check.sh" >&2; exit 2; }
repo="$(cd "$(dirname "$0")/.." && pwd)"
remote="${STARTER_PINNED_REMOTE:-origin}"

tag="$(python3 - "$repo" <<'PY'
import re
import sys
from pathlib import Path

repo = Path(sys.argv[1])
errors: list[str] = []

pyproject = (repo / "starter" / "pyproject.toml").read_text(encoding="utf-8")
wheel_matches = re.findall(
    r"download/(v[0-9]+\.[0-9]+\.[0-9]+)/infra2_sdk-([0-9]+\.[0-9]+\.[0-9]+)-py3",
    pyproject,
)
if len(wheel_matches) != 1:
    print(
        f"::error::starter/pyproject.toml: expected 1 download/vX.Y.Z/infra2_sdk-X.Y.Z-py3 URL, "
        f"found {len(wheel_matches)}",
        file=sys.stderr,
    )
    raise SystemExit(1)

tag, wheel_version = wheel_matches[0]
if tag != f"v{wheel_version}":
    print(
        f"::error::starter/pyproject.toml: release tag {tag} does not match wheel version "
        f"{wheel_version}",
        file=sys.stderr,
    )
    raise SystemExit(1)

compose = (repo / "starter" / "compose.yaml").read_text(encoding="utf-8")
compose_matches = re.findall(
    r"oci://ghcr\.io/wangzitian0/infra2-testkit-app:([^\s\"']+)",
    compose,
)
if compose_matches != [tag]:
    errors.append(
        f"starter/compose.yaml pins infra2-testkit-app to {compose_matches!r}, expected [{tag!r}]"
    )

devcontainer = (repo / "starter" / ".devcontainer" / "compose.yaml").read_text(encoding="utf-8")
devcontainer_matches = re.findall(
    r"infra2-devenv:([^\s}\"']+)",
    devcontainer,
)
if devcontainer_matches != [tag]:
    errors.append(
        f"starter/.devcontainer/compose.yaml pins infra2-devenv to {devcontainer_matches!r}, "
        f"expected [{tag!r}]"
    )

ci_yml = (repo / "starter" / "ci.yml").read_text(encoding="utf-8")
expected_workflows = {"images-verify", "images-publish", "release-tag"}
ci_matches = re.findall(
    r"app-(images-verify|images-publish|release-tag)\.yml@([^\s\"']+)",
    ci_yml,
)
seen = {name: ref for name, ref in ci_matches}
if len(ci_matches) != len(expected_workflows) or set(seen) != expected_workflows:
    errors.append(
        f"starter/ci.yml must pin each of {sorted(expected_workflows)} once, found {ci_matches!r}"
    )
else:
    for name in sorted(expected_workflows):
        if seen[name] != tag:
            errors.append(
                f"starter/ci.yml pins app-{name}.yml@{seen[name]}, expected @{tag}"
            )

if errors:
    for err in errors:
        print(f"::error::{err}", file=sys.stderr)
    raise SystemExit(1)

print(tag)
PY
)"

ls_rc=0
ls_err=""
ls_err="$(git -C "$repo" ls-remote --exit-code --tags "$remote" "refs/tags/${tag}" 2>&1 >/dev/null)" || ls_rc=$?
if [ "$ls_rc" -eq 2 ]; then
  echo "starter-pinned: ${tag} is not tagged yet on ${remote} (release PR); relying on starter-copy wheel check"
  exit 0
elif [ "$ls_rc" -ne 0 ]; then
  echo "::error::git ls-remote failed for ${remote} (exit ${ls_rc}): ${ls_err}" >&2
  exit 1
fi

name="starter-pinned-$$"
work="$(mktemp -d)"
app="$work/new-app"
tmp_ref="refs/remotes/starter-pinned/${tag}-$$"
sha="${GITHUB_SHA:-0000000000000000000000000000000000000000}"
image_repo="ghcr.io/wangzitian0/infra2-starter-pinned-check"
image_ref="${image_repo}:${sha:0:7}"
compose_started=0
dc_copy=""
dc_project=""

compose() { (cd "$app" && docker compose --project-name "$name" "$@"); }
cleanup() {
  if [ "$compose_started" -eq 1 ]; then
    compose --profile openpanel --profile llm --profile prefect down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  if [ -n "$dc_project" ] && command -v docker >/dev/null 2>&1; then
    docker compose --project-name "$dc_project" down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  if [ -n "$dc_copy" ] && command -v docker >/dev/null 2>&1; then
    dc_ids="$(docker ps -aq --filter "label=devcontainer.local_folder=${dc_copy}" 2>/dev/null || true)"
    if [ -n "$dc_ids" ]; then
      # shellcheck disable=SC2086
      docker rm -fv $dc_ids >/dev/null 2>&1 || true
    fi
  fi
  if command -v docker >/dev/null 2>&1; then
    docker rmi -f "$image_ref" "${name}-app" >/dev/null 2>&1 || true
  fi
  git -C "$repo" update-ref -d "$tmp_ref" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

case "$work" in
  "$repo"/*) echo "::error::the copy must live outside the repository" >&2; exit 1 ;;
esac

echo "::group::fetch scripts/app_images.py from ${tag}"
git -C "$repo" fetch --depth 1 --no-tags "$remote" "refs/tags/${tag}:${tmp_ref}"
if ! git -C "$repo" show "${tmp_ref}:scripts/app_images.py" >"$work/app_images.py"; then
  echo "::error::${tag} does not contain scripts/app_images.py" >&2
  exit 1
fi
echo "::endgroup::"

echo "::group::copy starter/ without changing any pin"
mkdir -p "$app"
cp -R "$repo/starter/." "$app/"
rm -rf "$app/web" # keep stripped until #522's optional frontend check owns it
find "$app" -name __pycache__ -prune -exec rm -rf {} +
echo "::endgroup::"

echo "::group::uv lock"
(cd "$app" && uv lock)
echo "::endgroup::"

echo "::group::build image with ${tag} scripts/app_images.py"
(
  cd "$app"
  GITHUB_OUTPUT="$work/github_output" python3 -I "$work/app_images.py" build \
    --images "{\"app\":\"${image_repo}\"}" \
    --sha "$sha" \
    --compose-file compose.yaml
)
echo "::endgroup::"

fail() {
  echo "::error::$1" >&2
  compose logs --tail 40 check app || true
  exit 1
}

echo "::group::up --no-build --wait using ${image_ref}"
cat >"$work/compose.override.yaml" <<YAML
services:
  app:
    image: ${image_ref}
YAML
for port in POSTGRES REDIS OTLP OTLP_GRPC OTLP_SIGNALS OPENPANEL LLM PREFECT APP; do
  export "TESTKIT_${port}_PORT=0"
done
TESTKIT_S3_PORT="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
export TESTKIT_S3_PORT
compose_started=1
compose -f compose.yaml -f "$work/compose.override.yaml" up --no-build --wait || fail "up --no-build --wait failed"
compose logs --no-log-prefix check
port="$(compose port app 8000)"
port="${port##*:}"
[ -n "$port" ] || fail "no host port for the App container"
echo "::endgroup::"

echo "::group::verify /health, GET /api/items, and POST /api/items rejected"
code="$(curl -sS --max-time 10 -o "$work/health.json" -w '%{http_code}' "http://127.0.0.1:${port}/health" || true)"
[ "$code" = 200 ] || fail "GET /health gave HTTP $code, not 200"
status="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("status"))' "$work/health.json")" \
  || fail "GET /health returned invalid JSON: $(cat "$work/health.json" 2>/dev/null || true)"
[ "$status" = healthy ] || fail "GET /health body status is '$status', not 'healthy': $(cat "$work/health.json")"
echo "GET /health: HTTP 200, status healthy"

code="$(curl -sS --max-time 10 -o "$work/items.json" -w '%{http_code}' "http://127.0.0.1:${port}/api/items" || true)"
[ "$code" = 200 ] || fail "GET /api/items gave HTTP $code, not 200: $(cat "$work/items.json" 2>/dev/null || true)"
python3 - "$work/items.json" <<'PY' || fail "GET /api/items body mismatch: $(cat "$work/items.json")"
import json
import sys

data = json.load(open(sys.argv[1], encoding="utf-8"))
expected = []
if data != expected:
    raise SystemExit(f"expected {expected!r}, got {data!r}")
PY
echo 'GET /api/items: HTTP 200 []'

code="$(curl -sS --max-time 10 -X POST -H 'Content-Type: application/json' -d '{"title":"pinned"}' -o "$work/created.json" -w '%{http_code}' "http://127.0.0.1:${port}/api/items" || true)"
[ "$code" = 405 ] || fail "POST /api/items gave HTTP $code, not 405: $(cat "$work/created.json" 2>/dev/null || true)"
echo "POST /api/items: HTTP 405 (read-only starter)"
echo "::endgroup::"

echo "::group::devcontainer up and pytest on fresh starter/ copy"
compose --profile openpanel --profile llm --profile prefect down --volumes --remove-orphans >/dev/null 2>&1 || true
compose_started=0

if ! command -v devcontainer >/dev/null 2>&1; then
  if [ "${REQUIRE_DEVCONTAINER:-0}" = "1" ]; then
    echo "::error::devcontainer CLI is required (REQUIRE_DEVCONTAINER=1) but not installed" >&2
    exit 1
  fi
  echo "starter-pinned: devcontainer CLI not installed; skipping devcontainer verification"
else
  dc_copy="$work/starter-devcontainer"
  dc_project="$(basename "$dc_copy")_devcontainer"
  mkdir -p "$dc_copy"
  cp -R "$repo/starter/." "$dc_copy/"
  rm -rf "$dc_copy/web"
  find "$dc_copy" -name __pycache__ -prune -exec rm -rf {} +

  env -u TESTKIT_IMAGE -u TESTKIT_DEVENV_IMAGE -u TESTKIT_PREFECT_IMAGE \
    -u TESTKIT_POSTGRES_PORT -u TESTKIT_REDIS_PORT -u TESTKIT_S3_PORT \
    -u TESTKIT_OTLP_GRPC_PORT -u TESTKIT_OTLP_HTTP_PORT \
    -u TESTKIT_OTLP_SIGNALS_PORT -u TESTKIT_APP_PORT \
    devcontainer up --workspace-folder "$dc_copy"
  devcontainer exec --workspace-folder "$dc_copy" uv run pytest -q
  echo "devcontainer verification: passed"
fi
echo "::endgroup::"

echo "starter-pinned: passed (${tag})"

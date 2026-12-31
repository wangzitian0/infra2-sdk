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

sandbox_yml = (repo / "starter" / "sandbox.yml").read_text(encoding="utf-8")
sandbox_matches = re.findall(
    r"wangzitian0/infra2-sdk/\.github/workflows/sandbox\.yml@([^\s\"']+)",
    sandbox_yml,
)
if sandbox_matches != [tag]:
    errors.append(
        f"starter/sandbox.yml pins sandbox.yml to {sandbox_matches!r}, expected [{tag!r}]"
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
web_image_repo="ghcr.io/wangzitian0/infra2-starter-pinned-web"
image_ref="${image_repo}:${sha:0:7}"
compose_started=0
pg_container=""
redis_container=""
dc_copy=""
dc_project=""

compose() { (cd "$app" && docker compose --project-name "$name" "$@"); }
cleanup() {
  if [ "$compose_started" -eq 1 ]; then
    compose --profile openpanel --profile llm --profile prefect down --volumes --remove-orphans >/dev/null 2>&1 || true
  fi
  if [ -n "$pg_container" ] && command -v docker >/dev/null 2>&1; then
    docker rm -fv "$pg_container" >/dev/null 2>&1 || true
  fi
  if [ -n "$redis_container" ] && command -v docker >/dev/null 2>&1; then
    docker rm -fv "$redis_container" >/dev/null 2>&1 || true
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

echo "::group::copy starter/ (keeping web/) without changing any pin"
mkdir -p "$app"
tar -C "$repo/starter" \
  --exclude='node_modules' \
  --exclude='.next' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='.ruff_cache' \
  --exclude='*.tsbuildinfo' \
  -cf - . | tar -C "$app" -xf -
echo "::endgroup::"

echo "::group::uv lock"
(cd "$app" && uv lock)
echo "::endgroup::"

if [ -f "$repo/src/infra2_sdk/data/shared_env.yaml" ] \
  && git -C "$repo" cat-file -e "${tmp_ref}:src/infra2_sdk/data/shared_env.yaml" 2>/dev/null \
  && ! git -C "$repo" diff --quiet "${tmp_ref}" -- src/infra2_sdk/data/shared_env.yaml; then
  echo "::group::re-export env.manifest.json with ${tag} (unreleased shared_env.yaml delta)"
  (
    cd "$app"
    uv sync --frozen --group dev
    uv run --no-sync python -m infra2_sdk.config export settings:Settings --json env.manifest.json \
      --include-shared-env runtime_identity telemetry browser_telemetry analytics storage llm jobs notify auth
  )
  echo "::endgroup::"
fi

echo "::group::run jobs.checks steps from starter/ci.yml against ${tag}"
pg_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
redis_port="$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')"
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  pg_container="${name}-pg"
  redis_container="${name}-redis"
  docker run -d --rm --name "$pg_container" \
    -e POSTGRES_USER=testkit -e POSTGRES_PASSWORD=testkit-postgres -e POSTGRES_DB=testkit \
    -p "127.0.0.1:${pg_port}:5432" postgres:16-alpine >/dev/null
  docker run -d --rm --name "$redis_container" \
    -p "127.0.0.1:${redis_port}:6379" redis:7-alpine >/dev/null
  for _ in $(seq 1 40); do
    docker exec "$pg_container" pg_isready -h 127.0.0.1 -U testkit -d testkit >/dev/null 2>&1 && break
    sleep 0.5
  done
  for _ in $(seq 1 40); do
    docker exec "$redis_container" redis-cli ping >/dev/null 2>&1 && break
    sleep 0.5
  done
fi
yaml_py="python3"
if ! python3 -c "import yaml" >/dev/null 2>&1; then
  if [ -x "$repo/.venv/bin/python" ] && "$repo/.venv/bin/python" -c "import yaml" >/dev/null 2>&1; then
    yaml_py="$repo/.venv/bin/python"
  else
    yaml_py="uv run --no-project --with pyyaml python"
  fi
fi
# shellcheck disable=SC2086
$yaml_py - "$app" "$work" "$pg_port" "$redis_port" <<'PY'
import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

app, work = Path(sys.argv[1]), Path(sys.argv[2])
pg_port, redis_port = sys.argv[3], sys.argv[4]
ci = yaml.safe_load((app / "ci.yml").read_text(encoding="utf-8"))
steps = ci["jobs"]["checks"]["steps"]
gh_out = work / "checks_output"
gh_out.write_text("", encoding="utf-8")
has_node = (
    subprocess.run(["sh", "-c", "command -v npm >/dev/null 2>&1"], check=False).returncode == 0
)

for idx, step in enumerate(steps, 1):
    run_cmd = step.get("run")
    if not run_cmd:
        continue
    cond = str(step.get("if") or "")
    if "hashFiles('web/package.json')" in cond:
        if not (app / "web" / "package.json").is_file():
            continue
        if not has_node:
            print(f"starter-pinned: skipping web npm step {idx} (npm not installed)")
            continue
    env = dict(os.environ)
    env["GITHUB_WORKSPACE"] = str(app)
    env["GITHUB_OUTPUT"] = str(gh_out)
    for key, val in (step.get("env") or {}).items():
        sval = str(val).replace("${{ github.workspace }}", str(app))
        sval = sval.replace("127.0.0.1:25432", f"127.0.0.1:{pg_port}")
        sval = sval.replace("127.0.0.1:26379", f"127.0.0.1:{redis_port}")
        env[str(key)] = sval
    cwd = app / str(step.get("working-directory")) if step.get("working-directory") else app
    print(f"--> checks step {idx} ({cwd.relative_to(app) if cwd != app else '.'}): {run_cmd.splitlines()[0]}")
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", run_cmd], cwd=cwd, env=env, check=False)
    if done.returncode != 0:
        raise SystemExit(f"starter/ci.yml checks step {idx} failed (exit {done.returncode})")
PY
if [ -n "$pg_container" ]; then
  docker rm -fv "$pg_container" >/dev/null 2>&1 || true
  pg_container=""
fi
if [ -n "$redis_container" ]; then
  docker rm -fv "$redis_container" >/dev/null 2>&1 || true
  redis_container=""
fi
echo "::endgroup::"

echo "::group::plan images (app and web) with ${tag} scripts/app_images.py"
mkdir -p "$work/plan"
(
  cd "$app" && GITHUB_ENV="$work/plan/github_env" python3 -I "$work/app_images.py" plan \
    --images "{\"app\":\"${image_repo}\",\"web\":\"${web_image_repo}\"}" \
    --sha "$sha" \
    --compose-file compose.yaml:web/compose.yaml \
    --dir "$work/plan"
)
python3 - "$work/plan/compose.images.json" "$work/plan/github_env" <<'PY'
import json
import sys
from pathlib import Path

plan = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
names = sorted((plan.get("services") or {}).keys())
print("image plan services:", names)
if not ({"app", "web"} <= set(names)):
    raise SystemExit(f"expected image plan to contain app and web, got {names}")
env_text = Path(sys.argv[2]).read_text(encoding="utf-8")
if "COMPOSE_FILE=" not in env_text or "compose.yaml" not in env_text or "web/compose.yaml" not in env_text:
    raise SystemExit(f"expected COMPOSE_FILE with compose.yaml and web/compose.yaml, got:\n{env_text}")
PY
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
[ "$code" = 401 ] || fail "POST /api/items gave HTTP $code, not 401: $(cat "$work/created.json" 2>/dev/null || true)"
echo "POST /api/items: HTTP 401 (auth required)"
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

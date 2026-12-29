#!/bin/sh
# Generate or drift-check src/lib/api/schema.ts from the backend OpenAPI schema.
# Usage:
#   sh scripts/check_types.sh --write   # regenerate src/lib/api/schema.ts
#   sh scripts/check_types.sh --check   # exit non-zero if schema.ts is stale
set -eu

mode="${1:---check}"
case "$mode" in
  --write|--check) ;;
  *)
    echo "usage: check_types.sh [--write|--check]" >&2
    exit 2
    ;;
esac

web_dir="$(cd "$(dirname "$0")/.." && pwd)"
app_dir="${OPENAPI_APP_DIR:-$(cd "$web_dir/.." && pwd)}"
schema_ts="$web_dir/src/lib/api/schema.ts"

if [ -n "${OPENAPI_PYTHON:-}" ]; then
  py="$OPENAPI_PYTHON"
elif [ -x "$app_dir/.venv/bin/python" ]; then
  py="$app_dir/.venv/bin/python"
elif [ -x "$app_dir/../.venv/bin/python" ]; then
  py="$app_dir/../.venv/bin/python"
else
  py="python3"
fi

tmp_dir="$(mktemp -d)"
trap 'rm -rf "$tmp_dir"' EXIT

"$py" "$web_dir/scripts/generate_openapi.py" --app-dir "$app_dir" --out "$tmp_dir/openapi.json"
"$web_dir/node_modules/.bin/openapi-typescript" "$tmp_dir/openapi.json" -o "$tmp_dir/schema.ts"

if [ "$mode" = "--write" ]; then
  cp "$tmp_dir/schema.ts" "$schema_ts"
  exit 0
fi

if [ ! -f "$schema_ts" ]; then
  echo "error: missing $schema_ts; run 'npm run types'" >&2
  exit 1
fi

if ! diff -u "$schema_ts" "$tmp_dir/schema.ts"; then
  echo "error: src/lib/api/schema.ts is out of date with the API OpenAPI schema; run 'npm run types'" >&2
  exit 1
fi

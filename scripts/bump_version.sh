#!/usr/bin/env bash
# Usage: scripts/bump_version.sh patch|minor|major
# pyproject.toml holds the version. This writes the copies that a tool cannot derive at build time.
set -euo pipefail
cd "$(dirname "$0")/.."
grep -q '^## Unreleased$' CHANGELOG.md || { echo "CHANGELOG.md has no '## Unreleased' section" >&2; exit 1; }
uv version --bump "${1:?patch, minor or major}" --no-sync >/dev/null
version="$(uv version --short)"
sed -i.bak -E "s#download/v[0-9.]+/infra2_sdk-[0-9.]+-py3#download/v${version}/infra2_sdk-${version}-py3#" starter/pyproject.toml
sed -i.bak -E "s#(infra2-testkit-app:v)[0-9.]+#\1${version}#" starter/compose.yaml
sed -i.bak -E "s#(wangzitian0/infra2-sdk/\.github/workflows/app-(images-verify|images-publish|release-tag)\.yml@v)[0-9.]+#\1${version}#" starter/ci.yml
sed -i.bak -E "s#(wangzitian0/infra2-sdk/\.github/workflows/sandbox\.yml@v)[0-9.]+#\1${version}#" starter/sandbox.yml
sed -i.bak -E "s#(infra2-testkit:v)[0-9.]+#\1${version}#" src/infra2_sdk/data/testkit.yaml
sed -i.bak -E "s#(infra2-devenv:v)[0-9.]+#\1${version}#" starter/.devcontainer/compose.yaml
sed -i.bak -E "s#(infra2-devenv:v)[0-9.]+#\1${version}#" canary/todo/.devcontainer/compose.yaml
sed -i.bak "s/^## Unreleased\$/## [${version}] - $(date -u +%F)/" CHANGELOG.md
rm starter/pyproject.toml.bak starter/compose.yaml.bak starter/ci.yml.bak starter/sandbox.yml.bak \
  src/infra2_sdk/data/testkit.yaml.bak starter/.devcontainer/compose.yaml.bak \
  canary/todo/.devcontainer/compose.yaml.bak CHANGELOG.md.bak
echo "${version}"

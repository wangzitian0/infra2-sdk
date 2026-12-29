#!/usr/bin/env bash
# Prints the compose file of the App template (docs/testkit.md): testkit.yaml and its sibling
# testkit_app.yaml, merged by Compose itself, with <image> as the image of the SDK.
# Usage: testkit_template.sh <path of testkit.yaml> <image>
set -euo pipefail
base="$1"
image="$2"
runtime=docker
command -v docker >/dev/null 2>&1 || runtime=podman
"$runtime" compose --project-name testkit-template --file "$base" --file "${base%.yaml}_app.yaml" \
  config --no-interpolate --no-path-resolution --no-normalize |
  sed "s|infra2-testkit:local|$image|g"

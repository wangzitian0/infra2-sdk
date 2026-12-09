#!/usr/bin/env bash
# Prints the digest that the registry holds for an image tag, and prints nothing when the
# registry has no such tag (#324 Slice 11). Each other answer fails: an error is never
# "no such tag", because the caller then pushes a second image for the tag.
# The token address and the answers are those of ghcr.io: 200 with a Docker-Content-Digest
# header for a tag, 404 for no tag, and also 404 for a tag whose media type the Accept header
# does not name. So the Accept header names each manifest type that a push can make.
# Usage: registry_tag_digest.sh <registry>/<repository> <tag>
# Environment: REGISTRY_USER and REGISTRY_TOKEN log in for the read; a public image needs
# none. REGISTRY_URL replaces https://<registry> for a registry at another address.
set -euo pipefail
image="$1"
tag="$2"
registry="${image%%/*}"
repository="${image#*/}"
if [ "$registry" = "$image" ] || [ -z "$repository" ] || [ -z "$tag" ]; then
  echo "::error::usage: registry_tag_digest.sh <registry>/<repository> <tag>" >&2
  exit 1
fi
base="${REGISTRY_URL:-https://$registry}"
accept="application/vnd.oci.image.index.v1+json"
accept="$accept, application/vnd.docker.distribution.manifest.list.v2+json"
accept="$accept, application/vnd.oci.image.manifest.v1+json"
accept="$accept, application/vnd.docker.distribution.manifest.v2+json"

# curl reads each credential from standard input, so no process list shows it.
login=""
if [ -n "${REGISTRY_TOKEN:-}" ]; then
  login="user = \"${REGISTRY_USER:-token}:${REGISTRY_TOKEN}\""
fi
if ! answer="$(printf '%s\n' "$login" | curl --silent --show-error --fail --max-time 30 \
  --config - "$base/token?service=$registry&scope=repository:$repository:pull")" \
  || ! token="$(printf '%s' "$answer" | python3 -c 'import json, sys; print(json.load(sys.stdin)["token"])')" \
  || [ -z "$token" ]; then
  echo "::error::$registry gives no read token for $repository" >&2
  exit 1
fi

headers="$(mktemp)"
trap 'rm -f "$headers"' EXIT
if ! status="$(printf 'header = "Authorization: Bearer %s"\n' "$token" | curl --silent \
  --show-error --max-time 30 --config - --head --header "Accept: $accept" --output /dev/null \
  --dump-header "$headers" --write-out '%{http_code}' "$base/v2/$repository/manifests/$tag")"; then
  echo "::error::$registry gives no answer for $image:$tag" >&2
  exit 1
fi
case "$status" in
  200)
    digest="$(tr -d '\r' <"$headers" | awk 'tolower($1) == "docker-content-digest:" {print $2}' | head -n 1)"
    if [[ ! "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
      echo "::error::$registry holds $image:$tag, and its answer has no digest" >&2
      exit 1
    fi
    echo "$digest"
    ;;
  404) ;;
  *)
    echo "::error::$registry answered HTTP $status for $image:$tag; only 404 means no such tag" >&2
    exit 1
    ;;
esac

#!/usr/bin/env bash
# Promotes the testkit image that CI pushed for <commit> to <tag>, then publishes the App
# template of <tag> with that image pinned by digest. A tag that the registry holds is never
# written again, so a second run adds only what is missing.
# Usage: release_testkit.sh <tag> <commit>
# Environment: REGISTRY_USER, REGISTRY_TOKEN, GITHUB_REPOSITORY_OWNER.
set -euo pipefail
tag="$1"
short_sha="$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]' | cut -c1-7)"
owner="$(printf '%s' "$GITHUB_REPOSITORY_OWNER" | tr '[:upper:]' '[:lower:]')"
image="ghcr.io/$owner/infra2-testkit"
template="ghcr.io/$owner/infra2-testkit-app"
echo "$REGISTRY_TOKEN" | docker login ghcr.io -u "$REGISTRY_USER" --password-stdin

digest="$(scripts/registry_tag_digest.sh "$image" "$tag")"
if [ -z "$digest" ]; then
  short_digest="$(scripts/registry_tag_digest.sh "$image" "$short_sha")"
  if [ -z "$short_digest" ]; then
    echo "::error::missing source short-SHA image $image:$short_sha; CI must push it before a release" >&2
    exit 1
  fi
  docker buildx imagetools create --tag "$image:$tag" "$image@$short_digest"
  digest="$(scripts/registry_tag_digest.sh "$image" "$tag")"
  if [ -z "$digest" ]; then
    echo "::error::promoted tag $image:$tag not found in the registry" >&2
    exit 1
  fi
fi
echo "testkit image: $image:$tag@$digest" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"

existing="$(scripts/registry_tag_digest.sh "$template" "$tag")"
if [ -n "$existing" ]; then
  echo "testkit template: $template@$existing (the registry holds $tag; no publish)" |
    tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"
  exit 0
fi
file="$(mktemp --suffix=.yaml)"
trap 'rm -f "$file"' EXIT
scripts/testkit_template.sh src/infra2_sdk/data/testkit.yaml "$image@$digest" >"$file"
docker compose --project-name testkit-template --file "$file" publish --yes --with-env "$template:$tag"
echo "testkit template: oci://$template:$tag" | tee -a "${GITHUB_STEP_SUMMARY:-/dev/null}"

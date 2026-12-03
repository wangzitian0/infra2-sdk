#!/usr/bin/env bash
# A release tag vX.Y.Z must point to a commit on main, or on the maintenance branch
# release/X.Y of the same minor line (#350). Prints the branch that holds the commit.
# Usage: check_release_branch.sh <tag> <commit>
set -euo pipefail
tag="$1"
commit="$2"
if [[ ! "$tag" =~ ^v([0-9]+)\.([0-9]+)\.[0-9]+$ ]]; then
  echo "::error::tag $tag is not a release tag vX.Y.Z" >&2
  exit 1
fi
line="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
for branch in main "release/$line"; do
  if git fetch --quiet origin "refs/heads/$branch" 2>/dev/null \
    && git merge-base --is-ancestor "$commit" FETCH_HEAD; then
    echo "$branch"
    exit 0
  fi
done
echo "::error::tag $tag: commit $commit is on neither main nor release/$line" >&2
exit 1

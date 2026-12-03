#!/usr/bin/env bash
# Prints the branch that may release the tag, and fails for another commit (#350).
# A tag of the line of main, or of a newer line, must point to a commit on main.
# A tag of an older line X.Y must point to a commit on its maintenance branch release/X.Y.
# Usage: check_release_branch.sh <tag> <commit>
set -euo pipefail
tag="$1"
commit="$2"
number='(0|[1-9][0-9]*)'
if [[ ! "$tag" =~ ^v${number}\.${number}\.${number}$ ]]; then
  echo "::error::tag $tag is not a release tag vX.Y.Z" >&2
  exit 1
fi
major="${BASH_REMATCH[1]}"
minor="${BASH_REMATCH[2]}"
git fetch --quiet origin refs/heads/main
main_head="$(git rev-parse FETCH_HEAD)"
main_version="$(git show "$main_head:pyproject.toml" | sed -n 's/^version = "\([0-9]*\)\.\([0-9]*\)\.[0-9]*"$/\1 \2/p' | head -n 1)"
if [ -z "$main_version" ]; then
  echo "::error::cannot read the version of pyproject.toml on main" >&2
  exit 1
fi
read -r main_major main_minor <<<"$main_version"
if ((major < main_major || (major == main_major && minor < main_minor))); then
  branch="release/$major.$minor"
  if git fetch --quiet origin "refs/heads/$branch" 2>/dev/null \
    && git merge-base --is-ancestor "$commit" FETCH_HEAD; then
    echo "$branch"
    exit 0
  fi
  echo "::error::tag $tag of the older line $major.$minor: commit $commit is not on $branch" >&2
  exit 1
fi
if git merge-base --is-ancestor "$commit" "$main_head"; then
  echo main
  exit 0
fi
echo "::error::tag $tag of line $major.$minor (main is line $main_major.$main_minor): commit $commit is not on main" >&2
exit 1

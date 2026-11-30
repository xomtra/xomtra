#!/usr/bin/env bash
# The branch a release tag must be on, printed for release.yml (docs/releasing.md):
# release/X.Y when the maintenance branch of the tag's line exists on origin (then every
# tag of that line must be on it, also one whose commit is on main too), else main.
# Fails when the commit is not on that branch. The CI on that branch signed its images.
#
#   scripts/ci/release-branch.sh <tag vX.Y.Z[-pre]> <commit sha> [repository directory]
set -euo pipefail
tag=$1 sha=$2 repo=${3:-.}
if [[ ! $tag =~ ^v([0-9]+)\.([0-9]+)\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
  echo "::error::not a release tag: $tag" >&2
  exit 1
fi
line="${BASH_REMATCH[1]}.${BASH_REMATCH[2]}"
if git -C "$repo" rev-parse -q --verify "refs/remotes/origin/release/$line" > /dev/null; then
  branch="release/$line"
else
  branch=main
fi
if ! git -C "$repo" merge-base --is-ancestor "$sha" "refs/remotes/origin/$branch"; then
  echo "::error::$tag does not point to a commit of $branch" >&2
  exit 1
fi
echo "$branch"

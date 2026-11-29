#!/usr/bin/env bash
# The previous release (N-1) for the upgrade tests (ADR 101): the highest stable release
# tag on origin, pre-releases excluded, that does not point at the checked out commit.
# A release tag pushed while the CI of its own commit still runs has no release and no
# images yet, so that commit is tested against the release before it.
#
#   scripts/ci/previous-release.sh [repository directory]
set -euo pipefail
REPO=${1:-$(cd "$(dirname "$0")/../.." && pwd)}
HEAD=$(git -C "$REPO" rev-parse HEAD)
# Annotated tags list the tag object and, as <tag>^{}, the commit; lightweight tags only
# the commit. The commit of a tag is its last line.
git -C "$REPO" ls-remote --tags origin 'v*' |
  awk -v head="$HEAD" '
    { tag = $2; sub(/^refs\/tags\//, "", tag); sub(/\^\{\}$/, "", tag); commit[tag] = $1 }
    END { for (t in commit) if (commit[t] != head) print t }' |
  grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1

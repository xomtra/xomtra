#!/usr/bin/env bash
# The previous release (N-1) for the upgrade tests (ADR 101): the highest stable release
# tag on origin, pre-releases excluded, that does not point at the checked out commit and
# whose GitHub release is published (its SHA256SUMS can be downloaded). A release tag
# pushed while the CI of its commit still runs has no release and no images yet, so every
# commit is tested against the last published release until then. Fails when there is none.
#
#   scripts/ci/previous-release.sh [repository directory]
#   RELEASE_BASE: where the release assets are (default: the GitHub releases of xomtra)
set -euo pipefail
REPO=${1:-$(cd "$(dirname "$0")/../.." && pwd)}
RELEASE_BASE=${RELEASE_BASE:-https://github.com/xomtra/xomtra/releases/download}
HEAD=$(git -C "$REPO" rev-parse HEAD)
# Annotated tags list the tag object and, as <tag>^{}, the commit; lightweight tags only
# the commit. The commit of a tag is its last line.
candidates=$(git -C "$REPO" ls-remote --tags origin 'v*' |
  awk -v head="$HEAD" '
    { tag = $2; sub(/^refs\/tags\//, "", tag); sub(/\^\{\}$/, "", tag); commit[tag] = $1 }
    END { for (t in commit) if (commit[t] != head) print t }' |
  { grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true; } | sort -rV)
# Only "not found" (HTTP 404, a missing file:// in tests) means not published; any other
# failure (network, 5xx, rate limit) stops, so N-1 never silently drops to an older release.
for tag in $candidates; do
  rc=0
  code=$(curl -sSL -r 0-0 -o /dev/null -w '%{http_code}' "$RELEASE_BASE/$tag/SHA256SUMS") || rc=$?
  case "$rc:$code" in
    0:2??|0:000) echo "$tag"; exit 0 ;;
    0:404|37:*) echo "previous-release: $tag has no published release yet, skipped" >&2 ;;
    *) echo "previous-release: cannot check the release of $tag (curl $rc, HTTP $code)" >&2
       exit 2 ;;
  esac
done
echo "previous-release: no published stable release" >&2
exit 1

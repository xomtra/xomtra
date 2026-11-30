#!/usr/bin/env bash
# Verify that IMAGE@DIGEST is signed by the CI workflow on BRANCH (default main) for
# COMMIT (release.yml). A patch release of an older line is built on its maintenance
# branch release/X.Y (docs/releasing.md).
#
#   scripts/ci/verify-signature.sh <repo owner/name> <image@digest> <commit sha> [branch]
#
# The main CI signs an image right after pushing it, so a tag pushed early can find the
# image before its signature (v0.12.0-rc.1). Only "no signatures found" is waited for
# (VERIFY_TRIES x VERIFY_SLEEP seconds, default 30 x 20); any other failure, such as a
# signature of another identity or commit, fails at once.
set -euo pipefail
repo=$1 ref=$2 sha=$3 branch=${4:-main}
if [[ $branch != main && ! $branch =~ ^release/[0-9]+\.[0-9]+$ ]]; then
  echo "::error::not a release branch: $branch" >&2
  exit 1
fi
tries=${VERIFY_TRIES:-30} pause=${VERIFY_SLEEP:-20}
err=$(mktemp)
trap 'rm -f "$err"' EXIT
for ((i = 1; i <= tries; i++)); do
  if cosign verify "$ref" \
    --certificate-identity "https://github.com/$repo/.github/workflows/ci.yml@refs/heads/$branch" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-github-workflow-sha "$sha" > /dev/null 2> "$err"; then
    exit 0
  fi
  if ! grep -q 'no signatures found' "$err"; then
    cat "$err" >&2
    echo "::error::$ref: cosign verify failed (see above): no signature of the CI on $branch for $sha" >&2
    exit 1
  fi
  [ "$i" -lt "$tries" ] || break
  echo "waiting for the signature of $ref (main CI still signing?)"
  sleep "$pause"
done
cat "$err" >&2
echo "::error::$ref has no signature of the main CI" >&2
exit 1

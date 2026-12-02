#!/usr/bin/env bash
# Staging run of a published release (ADR 103 point 4): the release installed as a user
# installs it (release archive, images pinned by digest, release signatures checked)
# next to a fake Home Assistant that replays a synthetic household
# (testing/xomtra_testing/replay_ha.py), then the daily work (sync, backfill, catalog,
# analyses) and a soak of SOAK_MINUTES with the live stream. Writes the metrics of the
# weekly dogfooding report to $OUT/staging.json and fails when the release misbehaves.
# Synthetic data only.
#
#   SOAK_MINUTES=90 OUT=staging-out scripts/ci/staging.sh vX.Y.Z
set -euo pipefail
TAG=${1:?release tag vX.Y.Z}
VERSION=${TAG#v}
SOAK_MINUTES=${SOAK_MINUTES:-90}
[[ "$SOAK_MINUTES" =~ ^[0-9]{1,3}$ ]] || { echo "SOAK_MINUTES must be a number of minutes" >&2; exit 2; }
HISTORY_DAYS=${HISTORY_DAYS:-60}
MAX_LAG_SECONDS=${MAX_LAG_SECONDS:-900}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$(mkdir -p "${OUT:-staging-out}" && cd "${OUT:-staging-out}" && pwd)

WORK=$(mktemp -d)
HA=xomtra-staging-replay-ha
export COMPOSE_PROJECT_NAME=xomtra-staging
COMPOSE_DIR=$WORK/xomtra/deploy/compose
dc() { docker compose -f "$COMPOSE_DIR/compose.yaml" "$@"; }
cleanup() {
  status=$?
  dc logs --no-color > "$OUT/compose.log" 2>&1 || true
  docker logs "$HA" > "$OUT/replay-ha.log" 2>&1 || true
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  docker rm -f "$HA" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  # The output is uploaded as a public artifact: the fake HA token must not be in it.
  # A scan that cannot finish (grep exit 2) keeps nothing either: fail closed.
  if [ -n "${token:-}" ]; then
    leak=$(mktemp) && scan=0 && { grep -rlF -- "$token" "$OUT" > "$leak" 2>/dev/null || scan=$?; }
    if [ "${scan:-2}" -eq 0 ]; then
      echo "::error::the fake HA token is in $(tr '\n' ' ' < "$leak"); removed" >&2
      xargs -r rm -f < "$leak"
      status=1
    elif [ "${scan:-2}" -ne 1 ]; then
      echo "::error::the token scan of $OUT failed; the output is removed" >&2
      rm -rf "${OUT:?}"/*
      status=1
    fi
    rm -f "$leak"
  fi
  exit "$status"
}
trap cleanup EXIT

# 1. The release as a user installs it (docs/releasing.md).
base="https://github.com/xomtra/xomtra/releases/download/$TAG"
(cd "$WORK" &&
  curl -fsSLO "$base/xomtra-$VERSION-compose.tar.gz" &&
  curl -fsSLO "$base/xomtra-$VERSION-images.env" &&
  curl -fsSLO "$base/SHA256SUMS" &&
  grep -E "  xomtra-$VERSION-(compose\.tar\.gz|images\.env)\$" SHA256SUMS > sums &&
  test "$(wc -l < sums)" -eq 2 &&
  sha256sum -c sums &&
  tar -xzf "xomtra-$VERSION-compose.tar.gz")
grep -E '^XOMTRA_(MCP|INGEST|CADDY)_IMAGE=' "$WORK/xomtra-$VERSION-images.env" > "$COMPOSE_DIR/.env"
# The release signature of every image (identity release.yml at this tag).
while IFS='=' read -r _ ref; do
  cosign verify "$ref" \
    --certificate-identity "https://github.com/xomtra/xomtra/.github/workflows/release.yml@refs/tags/$TAG" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com > /dev/null
  echo "signature ok: $ref"
done < "$COMPOSE_DIR/.env"
INGEST_IMAGE=$(sed -n 's/^XOMTRA_INGEST_IMAGE=//p' "$COMPOSE_DIR/.env")

# 2. The replay Home Assistant on the egress network, as `ha`. It runs in the ingest image
# of the release (hacore.synthetic) with the test helpers mounted (ADR 107 point 4).
token=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
echo "::add-mask::$token"
dc up --no-start ingest-stream
docker run -d --name "$HA" --network "${COMPOSE_PROJECT_NAME}_egress" --network-alias ha \
  -v "$REPO/testing:/opt/xomtra-testing:ro" -e PYTHONPATH=/opt/xomtra-testing \
  -e XOMTRA_FAKE_HA_TOKEN="$token" --entrypoint python "$INGEST_IMAGE" \
  -m xomtra_testing.replay_ha --host 0.0.0.0 --history-days "$HISTORY_DAYS" > /dev/null
{
  echo "XOMTRA_HA_URL=http://ha:8123"
  echo "XOMTRA_HA_TOKEN=$token"
} >> "$COMPOSE_DIR/.env"

start=$(date +%s)
# The stream is healthy only after its first commit (XOMTRA_STREAM_FLUSH_SECONDS, 300 s
# by default, as a user runs it): waiting for it here would time out. Its health counts
# in the verdict at the end of the soak.
dc up -d ingest-stream
dc up -d --wait --wait-timeout 300 mcp admin dagster-daemon
echo "{\"startup_s\": $(( $(date +%s) - start ))}" > "$WORK/startup.json"

# 3. The daily work, timed.
: > "$WORK/jobs.tsv"
job() {
  local t0 rc=0
  t0=$(date +%s)
  dc exec -T dagster-daemon xomtra-ingest "$@" > "$OUT/job-$1.log" 2>&1 || rc=$?
  printf '%s\t%s\t%s\n' "$1" "$(( $(date +%s) - t0 ))" "$rc" >> "$WORK/jobs.tsv"
  return 0
}
job sync
job backfill --start "${HISTORY_DAYS}d"
job transform
job catalog
job correlations
job anomalies
job findings-weekly

# 4. Soak: the live stream for SOAK_MINUTES, sampled every minute.
: > "$WORK/samples.tsv"
: > "$WORK/lags.txt"
end=$(( $(date +%s) + SOAK_MINUTES * 60 ))
while [ "$(date +%s)" -lt "$end" ]; do
  sleep 60
  lag=$(dc exec -T dagster-daemon python - <<'PY' | tail -n 1
import time
from hacore import bronze, lake
con = lake.connect(lake.LakeSettings.from_env(), read_only=True)
us = bronze.state_watermark_us(con)  # the stream's own watermark (epoch microseconds)
print(round(time.time() - us / 1e6) if us else -1)
PY
  ) || lag=-1
  echo "$lag" >> "$WORK/lags.txt" # one line per minute, -1 = not measured
  docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}' |
    awk -v lag="$lag" '{ print lag "\t" $0 }' >> "$WORK/samples.tsv"
done

# 5. Metrics and verdict.
dc ps --all --format json > "$WORK/ps.json"
# The replay HA runs outside compose: its state joins the listing as service replay-ha.
docker inspect --format \
  '{"Service":"replay-ha","State":"{{.State.Status}}","Health":"","ExitCode":{{.State.ExitCode}}}' \
  "$HA" >> "$WORK/ps.json"
# A service that crashed and was restarted by its restart policy is running again now.
# shellcheck disable=SC2046
docker inspect --format '{{.Name}}	{{.RestartCount}}' $(dc ps --all -q) "$HA" > "$WORK/restarts.tsv"
# Logs to a file with a checked exit: an empty log must not pass the traceback check.
{ dc logs --no-color && docker logs "$HA" 2>&1; } > "$WORK/all.log"
dc exec -T dagster-daemon python - > "$WORK/lake.json" <<'PY'
import json
from hacore import lake
con = lake.connect(lake.LakeSettings.from_env(), read_only=True)
q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
print(json.dumps({
    "states": q("SELECT count(*) FROM lake.bronze.ha_states"),
    "entities": q("SELECT count(DISTINCT entity_id) FROM lake.bronze.ha_states"),
    "findings": dict(con.execute(
        "SELECT finding_type, count(*) FROM lake.catalog.finding GROUP BY ALL").fetchall()),
}))
PY
lake_bytes=$(docker run --rm -v "${COMPOSE_PROJECT_NAME}_seaweedfs-data:/d:ro" \
  --entrypoint python "$INGEST_IMAGE" -c \
  "import os; print(sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk('/d') for f in fs))")
python3 "$REPO/scripts/ci/staging_report.py" --tag "$TAG" --jobs "$WORK/jobs.tsv" \
  --samples "$WORK/samples.tsv" --lags "$WORK/lags.txt" \
  --restarts "$WORK/restarts.tsv" --ps "$WORK/ps.json" --lake "$WORK/lake.json" \
  --lake-bytes "$lake_bytes" --startup "$WORK/startup.json" \
  --logs "$WORK/all.log" --max-lag "$MAX_LAG_SECONDS" --out "$OUT"

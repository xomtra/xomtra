#!/usr/bin/env bash
# Gate β point 3 (ADR 125 point 6): the whole nightly job `catalog_daily` without running
# out of memory, on an emulated host of the edition's minimum size, over the synthetic
# household `power_user` (SERIES series, DAYS days of history), RUNS consecutive runs.
# LOAD (ADR 164 point 8): b is that household; a a large installation, 870 series x 90 days
# and gate_beta_memory_dense.py's states on top; growth is load a with twice those states,
# one run, no verdict. Also measures the memory outside the analysis that the reserves of ADR 125
# point 7c must cover (idle, `ingest_hourly`).
#
#   compose: the images of this checkout with the default limits of compose.yaml, every
#            service under a cgroup of HOST_MIB - OS_RESERVE_MIB without swap (an 8 GB
#            host less the OS); the nightly job launched through the Dagster daemon.
#   addon:   the add-on image of this checkout under a cgroup of HOST_MIB -
#            HA_RESERVE_MIB (a 4 GB Home Assistant host less HA OS, Supervisor and
#            Core); the nightly job run by the worker's scheduler (`xomtra-ingest job`).
#
# The containers see a /proc/meminfo of the emulated host (MEMTOTAL_MIB), so the
# automatic budget of ADR 078 is the one a real host of that size gets. The fake Home
# Assistant (testing/xomtra_testing/replay_ha.py) runs outside the emulated host.
# Synthetic data only; the output is public.
#
#   XOMTRA_MCP_IMAGE=xomtra-mcp:ci XOMTRA_INGEST_IMAGE=xomtra-ingest:ci \
#   XOMTRA_CADDY_IMAGE=xomtra-caddy:ci OUT=out scripts/ci/gate-beta-memory.sh compose
#   ADDON_IMAGE=xomtra-addon:ci OUT=out scripts/ci/gate-beta-memory.sh addon
set -euo pipefail
EDITION=${1:?compose or addon}
RUNS=${RUNS:-3}
LOAD=${LOAD:-b}
case "$LOAD" in
  a) SERIES=870; DAYS=90; DENSE=1 ;;
  growth) SERIES=870; DAYS=90; DENSE=2 ;;
  b) SERIES=${SERIES:-1000}; DAYS=${DAYS:-365}; DENSE=0 ;;
  *) echo "LOAD must be a, b or growth" >&2; exit 2 ;;
esac
SAMPLE_SECONDS=${SAMPLE_SECONDS:-2}
IDLE_SECONDS=${IDLE_SECONDS:-120}
case "$EDITION" in
  compose) HOST_MIB=${HOST_MIB:-8192}; MEMTOTAL_MIB=${MEMTOTAL_MIB:-7800}
           LIMIT_MIB=$(( HOST_MIB - ${OS_RESERVE_MIB:-512} )) ;;
  addon)   HOST_MIB=${HOST_MIB:-4096}; MEMTOTAL_MIB=${MEMTOTAL_MIB:-3800}
           LIMIT_MIB=$(( HOST_MIB - ${HA_RESERVE_MIB:-1024} )) ;;
  *) echo "edition must be compose or addon" >&2; exit 2 ;;
esac
for v in RUNS SERIES DAYS DENSE SAMPLE_SECONDS IDLE_SECONDS HOST_MIB MEMTOTAL_MIB LIMIT_MIB; do
  [[ "${!v}" =~ ^[0-9]{1,6}$ ]] || { echo "$v must be a number" >&2; exit 2; }
done
REPO=$(cd "$(dirname "$0")/../.." && pwd)
OUT=$(mkdir -p "${OUT:-gate-beta-memory-out}" && cd "${OUT:-gate-beta-memory-out}" && pwd)
WORK=$(mktemp -d)
HA=xomtra-gb3-replay-ha
ADDON=xomtra-gb3-addon
NET=xomtra-gb3-hassio
export COMPOSE_PROJECT_NAME=xomtra-gb3
COMPOSE_DIR=$REPO/deploy/compose
dc() { docker compose -f "$COMPOSE_DIR/compose.yaml" -f "$WORK/host.yaml" --env-file "$WORK/.env" "$@"; }

# ---- the emulated host: a cgroup without swap, and its /proc/meminfo ----------------
driver=$(docker info -f '{{.CgroupDriver}}')
if [ "$driver" = systemd ]; then
  PARENT=xomtragb3.slice  # no dash: systemd would nest it under xomtra.slice
  CG=/sys/fs/cgroup/$PARENT
  printf '[Slice]\nMemoryAccounting=yes\nMemoryMax=%sM\nMemorySwapMax=0\n' "$LIMIT_MIB" |
    sudo tee "/run/systemd/system/$PARENT" > /dev/null
  sudo systemctl daemon-reload
  sudo systemctl start "$PARENT"
else
  PARENT=/xomtra-gb3
  CG=/sys/fs/cgroup$PARENT
  sudo mkdir -p "$CG"
  echo "${LIMIT_MIB}M" | sudo tee "$CG/memory.max" > /dev/null
  echo 0 | sudo tee "$CG/memory.swap.max" > /dev/null
fi
test "$(cat "$CG/memory.max")" -eq $(( LIMIT_MIB * 1024 * 1024 ))
awk -v total=$(( MEMTOTAL_MIB * 1024 )) -v limit=$(( LIMIT_MIB * 1024 )) '
  /^MemTotal:/ { printf "MemTotal:       %d kB\n", total; next }
  /^(MemFree|MemAvailable):/ { printf "%-16s%d kB\n", $1, limit; next }
  /^(SwapTotal|SwapFree):/ { printf "%-16s%d kB\n", $1, 0; next }
  { print }' /proc/meminfo > "$WORK/meminfo"
chmod 644 "$WORK/meminfo"

: > "$WORK/phase"
sampler_pid=
cleanup() {
  status=$?
  [ -n "$sampler_pid" ] && kill "$sampler_pid" 2>/dev/null || true
  docker logs "$HA" > "$OUT/replay-ha.log" 2>&1 || true
  if [ "$status" -ne 0 ]; then # the job log is what a reader of a failed run sees first
    for f in "$OUT"/*.log; do
      [ -f "$f" ] || continue
      echo "::group::$(basename "$f") (last 40 lines)"; tail -n 40 "$f" | grep -vF -- "${token:-@@}"; echo "::endgroup::"
    done
    [ "$EDITION" = addon ] && docker logs --tail 80 "$ADDON" 2>&1 | grep -vF -- "${token:-@@}"
    echo "OOM kills on the emulated host: $(awk '$1 == "oom_kill" { print $2 }' "$CG/memory.events" 2>/dev/null)"
    for d in "$CG"/*/; do
      [ -f "$d/memory.events" ] || continue
      echo "  $(basename "$d"): oom_kill $(awk '$1 == "oom_kill" { print $2 }' "$d/memory.events"), peak $(( $(cat "$d/memory.peak" 2>/dev/null || echo 0) / 1048576 )) MiB"
    done
  fi
  if [ "$EDITION" = compose ]; then
    dc logs --no-color > "$OUT/compose.log" 2>&1 || true
    dc down -v --remove-orphans > /dev/null 2>&1 || true
  else
    docker logs "$ADDON" > "$OUT/addon.log" 2>&1 || true
    docker rm -f "$ADDON" > /dev/null 2>&1 || true
    docker run --rm -v "$WORK/data:/data" --entrypoint rm "$ADDON_IMAGE" -rf /data/postgres \
      /data/lake /data/home > /dev/null 2>&1 || true
  fi
  docker rm -f "$HA" > /dev/null 2>&1 || true
  docker network rm "$NET" > /dev/null 2>&1 || true
  # The output is public: the fake HA token must not be in it.
  if [ -n "${token:-}" ] && grep -rlF -- "$token" "$OUT" > "$WORK/leak" 2>/dev/null; then
    xargs -r rm -f < "$WORK/leak"
    echo "::error::the fake HA token was in the output; those files were removed" >&2
    status=1
  fi
  exit "$status"
}
trap cleanup EXIT

phase() { echo "$1" > "$WORK/phase"; echo "== $1 ($(date -u +%H:%M:%S))"; }
cg_of() { # CONTAINER: its cgroup directory under the emulated host
  local id; id=$(docker inspect -f '{{.Id}}' "$1")
  find "$CG" -maxdepth 1 -type d -name "*$id*" | head -n 1
}
oom_kills() { # CGROUP DIR: oom_kill count of the cgroup and everything below it
  awk '$1 == "oom_kill" { print $2 }' "$1/memory.events"
}
oom_events() { # CGROUP DIR: times the cgroup hit memory.max and reclaim failed (memory.events oom)
  awk '$1 == "oom" { print $2 }' "$1/memory.events"
}
sampler() { # CGROUP DIR of the container that runs the analysis
  # Host and job container usage (with page cache), the container's anonymous memory and
  # the largest anonymous memory of one process in it (the analysis while it runs).
  local job=$1 phase_now anon largest
  set +e # a failed read must not end the sampler; the verdict checks every night has samples
  while :; do
    phase_now=$(cat "$WORK/phase")
    anon=$(awk '$1 == "anon" { print int($2 / 1048576) }' "$job/memory.stat")
    largest=$(cat "$job/cgroup.procs" 2>/dev/null |
      while read -r pid; do awk '/^RssAnon:/ { print $2 }' "/proc/$pid/status" 2>/dev/null; done |
      sort -n | tail -n 1)
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "$(date +%s)" "$phase_now" \
      $(( $(cat "$CG/memory.current") / 1048576 )) $(( $(cat "$job/memory.current") / 1048576 )) \
      "$anon" $(( ${largest:-0} / 1024 ))
    sleep "$SAMPLE_SECONDS"
  done >> "$OUT/samples.tsv"
}

token=$(head -c 24 /dev/urandom | base64 | tr -d '/+=')
echo "::add-mask::$token"
replay_args=(--host 0.0.0.0 --archetype power_user --series "$SERIES" --history-days "$DAYS")

# ---- install and load the history ----------------------------------------------------
phase install
if [ "$EDITION" = compose ]; then
  : "${XOMTRA_MCP_IMAGE:?}" "${XOMTRA_INGEST_IMAGE:?}" "${XOMTRA_CADDY_IMAGE:?}"
  {
    echo "XOMTRA_MCP_IMAGE=$XOMTRA_MCP_IMAGE"
    echo "XOMTRA_INGEST_IMAGE=$XOMTRA_INGEST_IMAGE"
    echo "XOMTRA_CADDY_IMAGE=$XOMTRA_CADDY_IMAGE"
    echo "XOMTRA_HA_URL=http://ha:8123"
    echo "XOMTRA_HA_TOKEN=$token"
    echo "XOMTRA_OPEN_METEO_ENABLED=true"
  } > "$WORK/.env"
  # Every service on the emulated host, with its meminfo; limits as compose.yaml sets them.
  docker compose -f "$COMPOSE_DIR/compose.yaml" --env-file "$WORK/.env" config --services |
    awk -v p="$PARENT" -v m="$WORK/meminfo" 'BEGIN { print "services:" }
      { printf "  %s:\n    cgroup_parent: %s\n    volumes: [\"%s:/proc/meminfo:ro\"]\n", $1, p, m }' \
    > "$WORK/host.yaml"
  dc up --no-start ingest-stream
  docker run -d --name "$HA" --network "${COMPOSE_PROJECT_NAME}_egress" --network-alias ha \
    -v "$REPO/testing:/opt/xomtra-testing:ro" -e PYTHONPATH=/opt/xomtra-testing \
    -e XOMTRA_FAKE_HA_TOKEN="$token" --entrypoint python "$XOMTRA_INGEST_IMAGE" \
    -m xomtra_testing.replay_ha "${replay_args[@]}" > /dev/null
  # Everything a user starts; Caddy may stop for want of an address, it serves nothing here.
  dc up -d || true
  dc up -d --wait --wait-timeout 600 mcp admin dagster-daemon dagster-webserver
  ingest() { dc exec -T dagster-daemon xomtra-ingest "$@"; }
  loader() { # the test helpers only in a throwaway container (ADR 107 point 4)
    dc run --rm --no-deps -T -v "$REPO/testing:/opt/xomtra-testing:ro" \
      -e PYTHONPATH=/opt/xomtra-testing dagster-daemon python - "$@"
  }
  py() { dc exec -T dagster-daemon python - "$@"; }
else
  : "${ADDON_IMAGE:?}"
  mkdir -p "$WORK/data"
  cat > "$WORK/data/options.json" <<'JSON'
{"log_level": "info", "states_retention_days": 400, "statistics_5min_retention_days": 10,
 "statistics_hour_retention_days": 1825}
JSON
  docker network create --subnet 172.30.32.0/23 "$NET" > /dev/null
  # The Supervisor's proxy of Core is http://supervisor/core: the replay HA answers there.
  docker run -d --name "$HA" --network "$NET" --network-alias supervisor \
    --sysctl net.ipv4.ip_unprivileged_port_start=0 \
    -v "$REPO/testing:/opt/xomtra-testing:ro" -e PYTHONPATH=/opt/xomtra-testing \
    -e XOMTRA_FAKE_HA_TOKEN="$token" --entrypoint python "$ADDON_IMAGE" \
    -m xomtra_testing.replay_ha "${replay_args[@]}" --port 80 > /dev/null
  docker run -d --name "$ADDON" --network "$NET" --ip 172.30.33.5 --cgroup-parent "$PARENT" \
    -v "$WORK/data:/data" -v "$WORK/meminfo:/proc/meminfo:ro" \
    -e SUPERVISOR_TOKEN="$token" -e TZ=UTC "$ADDON_IMAGE" > /dev/null
  i=0
  until docker exec "$ADDON" python3 -c \
    "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)" \
    > /dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -le 150 ] || { echo "the add-on did not become healthy" >&2; exit 1; }
    sleep 2
  done
  # As the worker's run script: its user, secrets and DuckDB settings.
  ingest() {
    docker exec "$ADDON" sh -c '. /usr/local/bin/xomtra-env && cd /data/home &&
      export HOME=/data/home XOMTRA_SECRETS_FILE=/run/xomtra-secrets/ingest.env \
        XOMTRA_HA_TOKEN="$(container_env SUPERVISOR_TOKEN)" \
        XOMTRA_DUCKDB_TEMP_DIR=/data/duckdb-tmp XOMTRA_DUCKDB_MEMORY_LIMIT=512MB \
        XOMTRA_OPEN_METEO_ENABLED=true &&
      exec s6-setuidgid xomtra xomtra-ingest "$@"' sh "$@"
  }
  py() {
    docker exec -i "$ADDON" sh -c '. /usr/local/bin/xomtra-env && cd /tmp &&
      export HOME=/tmp XOMTRA_SECRETS_FILE=/run/xomtra-secrets/ingest.env &&
      exec s6-setuidgid xomtra python3 - "$@"' sh "$@"
  }
  # The test helpers come from a copy outside the add-on's /data, removed after loading.
  loader() {
    docker cp "$REPO/testing/xomtra_testing" "$ADDON:/tmp/xomtra_testing" &&
      docker exec "$ADDON" chmod -R a+rX /tmp/xomtra_testing &&
      docker exec -i "$ADDON" sh -c '. /usr/local/bin/xomtra-env && cd /tmp &&
        export HOME=/tmp XOMTRA_SECRETS_FILE=/run/xomtra-secrets/ingest.env PYTHONPATH=/tmp &&
        exec s6-setuidgid xomtra python3 - "$@"' sh "$@"
    local rc=$?
    docker exec "$ADDON" rm -rf /tmp/xomtra_testing
    return "$rc"
  }
fi
if [ "$EDITION" = compose ]; then images="$XOMTRA_MCP_IMAGE $XOMTRA_INGEST_IMAGE $XOMTRA_CADDY_IMAGE"
else images=$ADDON_IMAGE; fi
# shellcheck disable=SC2086
docker image inspect -f '{{index .RepoTags 0}} {{.Id}}' $images > "$OUT/images.txt"

# The replay HA builds the whole household before it listens (minutes for 1,000 x 365).
i=0
until docker logs "$HA" 2>&1 | grep -q '^replay HA: '; do
  docker inspect -f '{{.State.Running}}' "$HA" | grep -q true || { echo "the replay HA stopped" >&2; exit 1; }
  i=$((i + 1)); [ "$i" -le 360 ] || { echo "the replay HA did not start listening" >&2; exit 1; }
  sleep 5
done
docker logs "$HA" 2>&1 | grep '^replay HA: '

# Loading only, before anything is measured: the edition's own hourly job may start at the
# same moment and both create the first SQLMesh plan, or the new network may not resolve yet.
# Each of these commands can be repeated; the measured nights never are.
load_step() { # LOG COMMAND...
  local log=$1 try; shift
  for try in 1 2 3; do
    if ingest "$@" >> "$log" 2>&1; then return 0; fi
    echo "loading: '$1' failed (attempt $try of 3)" | tee -a "$log" >&2
    sleep 60
  done
  return 1
}

phase load
t0=$(date +%s)
load_step "$OUT/load-sync.log" sync
# The state history written straight into bronze (gate_beta_memory_load.py; a backfill
# through the recorder API needs ~180,000 round trips for a year), then silver restated
# in 30-day pieces, oldest first.
loader "$SERIES" "$DAYS" < "$REPO/scripts/ci/gate_beta_memory_load.py" > "$OUT/load-backfill.log" 2>&1
tail -n 1 "$OUT/load-backfill.log"
if [ "$DENSE" -gt 0 ]; then
  py "$DENSE" < "$REPO/scripts/ci/gate_beta_memory_dense.py" > "$OUT/load-dense.log" 2>&1
  tail -n 1 "$OUT/load-dense.log"
fi
for (( from = DAYS; from > 0; from -= 30 )); do
  to=$(( from > 30 ? from - 30 : 0 ))
  t1=$(date +%s)
  load_step "$OUT/load-backfill.log" restate \
    --start "$(date -u -d "-$from days" +%FT%T)" --end "$(date -u -d "-$to days" +%FT%T)"
  echo "restate ${from}d..${to}d: $(( $(date +%s) - t1 )) s" | tee -a "$OUT/load-backfill.log"
done
load_step "$OUT/load-transform.log" transform
echo "{\"load_s\": $(( $(date +%s) - t0 ))}" > "$OUT/load.json"

# ---- measure ---------------------------------------------------------------------------
if [ "$EDITION" = compose ]; then
  # A fresh cgroup for the daemon: the loading above ran in it and is not a night.
  dc restart dagster-daemon > /dev/null
  JOB_CONTAINER=$(dc ps -q dagster-daemon)
  run_job() { py "$1" < "$REPO/scripts/ci/gate_beta_memory_dagster.py"; }
else
  JOB_CONTAINER=$ADDON
  run_job() { ingest job "$1"; }
fi
JOB_CG=$(cg_of "$JOB_CONTAINER")
[ -n "$JOB_CG" ] || { echo "no cgroup of the job container under $CG" >&2; exit 1; }
printf 'ts\tphase\thost_mib\tjob_container_mib\tjob_anon_mib\tlargest_anon_mib\n' > "$OUT/samples.tsv"
sampler "$JOB_CG" &
sampler_pid=$!

phase idle
sleep "$IDLE_SECONDS"
: > "$OUT/steps.tsv"
step() { # NAME JOB
  local t0 rc=0 kills0 kills1
  kills0=$(oom_kills "$CG")
  phase "$1"
  t0=$(date +%s)
  run_job "$2" > "$OUT/$1.log" 2>&1 || rc=$?
  kills1=$(oom_kills "$CG")
  printf '%s\t%s\t%s\t%s\t%s\n' "$1" "$2" "$(( $(date +%s) - t0 ))" "$rc" \
    "$(( kills1 - kills0 ))" >> "$OUT/steps.tsv"
  phase "after-$1"
  sleep 10
}
step hourly-0 ingest_hourly
for n in $(seq 1 "$RUNS"); do
  step "nightly-$n" catalog_daily
  step "hourly-$n" ingest_hourly
done
kill "$sampler_pid" 2>/dev/null || true
sampler_pid=

# ---- evidence ------------------------------------------------------------------------
py < "$REPO/scripts/ci/gate_beta_memory_runs.py" > "$OUT/runs.json"
{
  echo "{\"edition\": \"$EDITION\", \"load_name\": \"$LOAD\", \"host_mib\": $HOST_MIB, \"limit_mib\": $LIMIT_MIB,"
  echo " \"memtotal_mib\": $MEMTOTAL_MIB, \"series\": $SERIES, \"days\": $DAYS, \"runs\": $RUNS,"
  echo " \"cgroup_driver\": \"$driver\", \"kernel\": \"$(uname -r)\","
  echo " \"host_peak_mib\": $(( $(cat "$CG/memory.peak") / 1048576 )),"
  echo " \"host_oom_kills\": $(oom_kills "$CG"), \"host_oom_events\": $(oom_events "$CG"),"
  echo " \"job_container_limit\": \"$(cat "$JOB_CG/memory.max")\","
  echo " \"job_container_swap\": \"$(cat "$JOB_CG/memory.swap.max" 2>/dev/null || echo n/a)\","
  echo " \"job_container_oom_kills\": $(oom_kills "$JOB_CG"),"
  echo " \"job_container_oom_events\": $(oom_events "$JOB_CG"),"
  # Restarts of every container of the edition, not only the job container.
  if [ "$EDITION" = compose ]; then all=$(dc ps -aq); else all=$ADDON; fi
  # shellcheck disable=SC2086 # one container id per word
  echo " \"restarts\": $(docker inspect -f '{{.RestartCount}}' $all | awk '{ n += $1 } END { print n + 0 }')}"
} > "$OUT/host.json"
if [ "$EDITION" = compose ]; then
  for c in $(dc ps -q); do
    d=$(cg_of "$c") || true
    [ -n "$d" ] || continue
    printf '%s\t%s\t%s\t%s\n' "$(docker inspect -f '{{.Name}}' "$c")" \
      $(( $(cat "$d/memory.peak") / 1048576 )) "$(cat "$d/memory.max")" "$(oom_kills "$d")"
  done > "$OUT/containers.tsv"
fi
python3 "$REPO/scripts/ci/gate_beta_memory_report.py" "$OUT"

#!/bin/sh
# Starts the add-on image like the Supervisor would (a /data volume with options.json,
# SUPERVISOR_TOKEN, the hassio network) and waits until Postgres, the catalog, the MCP
# server and the admin GUI are up; the admin GUI is called like HA Ingress does it.
# Home Assistant is not reachable here; the worker keeps retrying, which is expected.
#   addon/xomtra/smoke-test.sh xomtra-addon:ci
set -eu
IMAGE=${1:?image}
DATA=$(mktemp -d)
NAME=xomtra-addon-smoke
NET=xomtra-smoke-hassio
cat >"$DATA/options.json" <<'JSON'
{"log_level": "info", "states_retention_days": 90, "statistics_5min_retention_days": 90,
 "statistics_hour_retention_days": 1825}
JSON
cleanup() {
  docker logs "$NAME" 2>&1 | tail -80
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT
# Like the Supervisor's hassio network: Home Assistant's Ingress proxy is 172.30.32.2.
docker network create --subnet 172.30.32.0/23 "$NET" >/dev/null
docker run -d --name "$NAME" --network "$NET" --ip 172.30.33.5 -p 127.0.0.1:18000:8000 \
  -v "$DATA:/data" -e SUPERVISOR_TOKEN=smoke-test -e TZ=Europe/Prague "$IMAGE" >/dev/null

# GET on the admin GUI from address $1 with the headers of HA Ingress (with the groups
# $2, none when empty); prints the status. No Home Assistant runs here: without groups
# the GUI cannot prove an administrator and must refuse (fail-closed).
ingress_get() {
  docker run --rm --network "$NET" --ip "$1" --entrypoint python3 "$IMAGE" -c '
import sys, urllib.error, urllib.request
headers = {
    "X-Ingress-Path": "/api/hassio_ingress/smoke", "X-Forwarded-Host": "ha.local:8123",
    "X-Remote-User-Id": "u1", "X-Remote-User-Name": "smoke"}
if sys.argv[1]:
    headers["X-Remote-User-Groups"] = sys.argv[1]
req = urllib.request.Request("http://172.30.33.5:8100/tokens", headers=headers)
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read().decode()
        assert "/api/hassio_ingress/smoke/catalog" in body, body[:500]
        print(r.status)
except urllib.error.HTTPError as err:
    print(err.code)' "${2-system-admin}"
}

i=0
until curl -fsS http://127.0.0.1:18000/healthz >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -gt 90 ]; then echo "MCP server did not become healthy" >&2; exit 1; fi
  sleep 2
done
echo "MCP server healthy after ~$((i * 2)) s"

# The worker runs and the secrets and the cluster are in /data, not in the image.
docker exec "$NAME" /command/s6-svstat /run/service/worker | grep -q '^up'
i=0
until docker exec "$NAME" python3 -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8100/healthz", timeout=5)' 2>/dev/null; do
  i=$((i + 1))
  if [ "$i" -gt 30 ]; then echo "Admin GUI did not start" >&2; exit 1; fi
  sleep 2
done
# Only Home Assistant's Ingress proxy may open the admin GUI.
test "$(ingress_get 172.30.32.2)" = 200
test "$(ingress_get 172.30.32.9)" = 403
test "$(ingress_get 172.30.32.2 '')" = 403
echo "Admin GUI answers HA Ingress only"
docker exec "$NAME" test -s /data/secrets.env
docker exec "$NAME" test -s /data/postgres/PG_VERSION
test "$(docker exec "$NAME" stat -c %a /data/secrets.env)" = 600

# ADR 107 point 3: the MCP server under its own user, holding neither the token of Home
# Assistant nor the keys of the others, and unable to read them. Reading the environ of
# another uid needs CAP_SYS_PTRACE, which docker exec has only with --privileged.
docker exec --privileged -i "$NAME" python3 - <<'PY'
import os

def proc(script):  # pid of the console script (argv[1] of its python)
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            argv = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        except OSError:
            continue
        if len(argv) > 1 and os.path.basename(argv[1]) == script.encode():
            return pid
    raise SystemExit(f"{script} is not running")

def status(pid, key):
    return next(l.split()[1:] for l in open(f"/proc/{pid}/status") if l.startswith(key + ":"))

def environ(pid):
    raw = open(f"/proc/{pid}/environ", "rb").read().decode().split("\0")
    return dict(item.split("=", 1) for item in raw if "=" in item)

pids = {s: proc(s) for s in ("xomtra-mcp", "xomtra-admin", "xomtra-ingest")}
uids = {s: status(p, "Uid")[0] for s, p in pids.items()}
assert uids == {"xomtra-mcp": "10003", "xomtra-admin": "10001", "xomtra-ingest": "10001"}, uids
assert "10001" not in status(pids["xomtra-mcp"], "Groups"), "MCP is in group xomtra"
assert environ(pids["xomtra-ingest"]).get("XOMTRA_HA_TOKEN") == "smoke-test"
mcp = environ(pids["xomtra-mcp"])
leaked = {
    k for k in ("SUPERVISOR_TOKEN", "XOMTRA_HA_TOKEN", "POSTGRES_PASSWORD",
                "XOMTRA_SETTINGS_KEY", "XOMTRA_ADMIN_SESSION_KEY", "XOMTRA_AUDIT_ADMIN_PASSWORD")
    if mcp.get(k)
}
assert not leaked and "smoke-test" not in mcp.values(), leaked
# ADR 107 point 2: the catalog as the role that may only read it.
assert mcp.get("XOMTRA_LAKE_PG_USER") == "ducklake_reader", mcp.get("XOMTRA_LAKE_PG_USER")
open("/tmp/xomtra-pids", "w").write(" ".join(pids.values()))
PY
docker exec -u xomtra-mcp "$NAME" python3 -c '
import os, sys
mcp, admin, worker = open("/tmp/xomtra-pids").read().split()
for path in [f"/proc/{worker}/environ", f"/proc/{admin}/environ", "/proc/1/environ",
             "/data/secrets.env", "/run/xomtra-secrets/admin.env",
             "/run/xomtra-secrets/ingest.env", "/run/s6/container_environment/SUPERVISOR_TOKEN"]:
    try:
        open(path, "rb").read()
    except PermissionError:
        continue
    sys.exit(f"the MCP user can read {path}")
open("/run/xomtra-secrets/mcp.env").read()
def fail(err):
    raise err

for root, dirs, files in os.walk("/data/lake", onerror=fail):
    assert not os.access(root, os.W_OK), f"the MCP user can write {root}"
    for name in files:
        assert os.access(os.path.join(root, name), os.R_OK), f"cannot read {root}/{name}"
try:
    os.listdir("/data/duckdb-tmp")
except PermissionError:
    pass
else:
    sys.exit("the MCP user can list the spill files of the worker")'
echo "The MCP server runs as its own user and cannot read the others' secrets"

# psql as the cluster's superuser inside the add-on; prints the bare result.
psql_q() { # DB SQL
  docker exec "$NAME" sh -c '. /data/secrets.env && PGPASSWORD=$POSTGRES_PASSWORD psql -qtA -h 127.0.0.1 -U postgres -d "$1" -c "$2"' sh "$1" "$2"
}

# A restart keeps the generated secrets (the catalog stays readable). The restart also
# plays a restore from a Home Assistant backup, which leaves the lake out
# (backup_exclude): one Parquet file in the catalog, an empty /data/lake.
echo "Writing a smoke table to the lake"
docker exec "$NAME" sh -c '. xomtra-env && cd /data/home && HOME=/data/home XOMTRA_SECRETS_FILE=/run/xomtra-secrets/ingest.env s6-setuidgid xomtra python3 -c "
from hacore.lake import LakeSettings, connect
connect(LakeSettings.from_env()).execute(\"CREATE TABLE lake.smoke_restore AS SELECT 1 AS x\")"'
files=$(psql_q ducklake 'SELECT count(*) FROM ducklake_data_file')
echo "Lake before the restore: $files data file(s) in the catalog; /data/lake:"
docker exec "$NAME" find /data/lake -type f
test "$files" -gt 0 || { echo "The smoke table wrote no Parquet file" >&2; exit 1; }
audit_oid=$(psql_q postgres "SELECT oid FROM pg_database WHERE datname = 'audit'")
test -n "$audit_oid"
before=$(docker exec "$NAME" md5sum /data/secrets.env)
docker stop "$NAME" >/dev/null
docker run --rm -v "$DATA:/data" --entrypoint find "$IMAGE" /data/lake -mindepth 1 -delete
docker start "$NAME" >/dev/null
i=0
until curl -fsS http://127.0.0.1:18000/healthz >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -gt 90 ]; then echo "MCP server did not come back after a restart" >&2; exit 1; fi
  sleep 2
done
test "$before" = "$(docker exec "$NAME" md5sum /data/secrets.env)"
# The lost lake was started anew; the audit database (tokens, settings) is the same one.
docker logs "$NAME" 2>&1 | grep -q 'The lake is missing' ||
  { echo "No restore message in the log" >&2; exit 1; }
# (The health check writes its own file again on start: look for the smoke table only.)
test "$(psql_q ducklake "SELECT count(*) FROM ducklake_table WHERE table_name = 'smoke_restore'")" = 0 ||
  { echo "The catalog still names the smoke table" >&2; exit 1; }
test "$(psql_q postgres "SELECT oid FROM pg_database WHERE datname = 'audit'")" = "$audit_oid" ||
  { echo "The audit database was recreated" >&2; exit 1; }
# DuckLake's commit retries are not logged as Postgres errors (also on the new catalog).
test "$(psql_q ducklake 'SHOW log_min_messages')" = fatal ||
  { echo "log_min_messages of the catalog is not fatal" >&2; exit 1; }
echo "Restore without the lake starts a new lake and keeps the audit database"

# Memory at rest (target <= 2 GiB, plan 1c.2 PR 9): every service has started and
# answered once; the lake is empty here, so this is the floor, not a measurement with
# a real installation.
until docker exec "$NAME" python3 -c 'import urllib.request as u; u.urlopen("http://127.0.0.1:8100/healthz", timeout=5)' 2>/dev/null; do sleep 2; done
test "$(ingress_get 172.30.32.2)" = 200
sleep "${SETTLE_SECONDS:-60}"
docker exec "$NAME" python3 -c '
import os
rows = []
for pid in filter(str.isdigit, os.listdir("/proc")):
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().replace(b"\0", b" ").decode()[:70]
        rss = next(int(l.split()[1]) for l in open(f"/proc/{pid}/status") if l.startswith("VmRSS"))
    except (OSError, StopIteration):
        continue
    rows.append((rss, cmd))
for rss, cmd in sorted(rows, reverse=True)[:12]:
    print(f"{rss / 1024:8.1f} MiB  {cmd}")'
used=$(docker stats --no-stream --format '{{.MemUsage}}' "$NAME" | cut -d/ -f1 | tr -d ' ')
bytes=$(python3 -c '
import re, sys
n, unit = re.fullmatch(r"([0-9.]+)([KMG]i?B|B)", sys.argv[1]).groups()
scale = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30, "kB": 1e3, "MB": 1e6, "GB": 1e9}
print(int(float(n) * scale[unit]))' "$used")
echo "Memory at rest: $used (limit 2 GiB)"
test "$bytes" -le $((2 * 1024 * 1024 * 1024)) || { echo "Memory at rest above 2 GiB" >&2; exit 1; }
echo "Add-on smoke test passed"

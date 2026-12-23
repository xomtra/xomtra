#!/usr/bin/env bash
# Upgrade test of the compose installation (ADR 101): the previous release (N-1, its
# release archive and its images pinned by digest) with data of a throwaway Home
# Assistant, then the upgrade to this checkout and its images, the way docs/setup/
# docker.md describes it (unpack the new compose directory over the old one, .env and
# volumes stay, `docker compose up -d`). Checks that the migrations ran, the data and
# findings stayed, and tokens still work.
#
#   XOMTRA_MCP_IMAGE=xomtra-mcp:ci XOMTRA_INGEST_IMAGE=xomtra-ingest:ci \
#   HA_IMAGE=homeassistant/home-assistant:<version> scripts/ci/upgrade-compose.sh [vX.Y.Z]
set -euo pipefail
: "${XOMTRA_MCP_IMAGE:?image of this checkout}" "${XOMTRA_INGEST_IMAGE:?image of this checkout}"
: "${HA_IMAGE:?Home Assistant image}"
REPO=$(cd "$(dirname "$0")/../.." && pwd)
NEW_MCP=$XOMTRA_MCP_IMAGE
NEW_INGEST=$XOMTRA_INGEST_IMAGE
unset XOMTRA_MCP_IMAGE XOMTRA_INGEST_IMAGE

# N-1: the highest stable release tag that is not this commit (previous-release.sh).
PREV_TAG=${1:-$("$REPO/scripts/ci/previous-release.sh" "$REPO")}
PREV=${PREV_TAG#v}
echo "Upgrade from $PREV_TAG to this checkout"

WORK=$(mktemp -d)
HA=xomtra-upgrade-ha
export COMPOSE_PROJECT_NAME=xomtra-upgrade
COMPOSE_DIR=$WORK/xomtra/deploy/compose
dc() { docker compose -f "$COMPOSE_DIR/compose.yaml" "$@"; }
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then dc logs --no-color 2>/dev/null | tail -n 300 || true; fi
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  docker rm -f "$HA" >/dev/null 2>&1 || true
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT

# 1. The previous release as a user installs it: archive, checksums, pinned images.
base="https://github.com/xomtra/xomtra/releases/download/$PREV_TAG"
(cd "$WORK" &&
  curl -fsSLO "$base/xomtra-$PREV-compose.tar.gz" &&
  curl -fsSLO "$base/xomtra-$PREV-images.env" &&
  curl -fsSLO "$base/SHA256SUMS" &&
  # Both files must be listed (--ignore-missing alone would skip an unlisted one). The
  # sums come from the same release: this guards against a broken download, the
  # digests in images.env pin the images.
  grep -E "  xomtra-$PREV-(compose\.tar\.gz|images\.env)\$" SHA256SUMS > sums &&
  test "$(wc -l < sums)" -eq 2 &&
  sha256sum -c sums &&
  tar -xzf "xomtra-$PREV-compose.tar.gz")
grep -E '^XOMTRA_(MCP|INGEST|CADDY)_IMAGE=' "$WORK/xomtra-$PREV-images.env" > "$COMPOSE_DIR/.env"
cat "$COMPOSE_DIR/.env"
# The check is required for every pull request (ADR 101): a dropped connection to a
# registry while pulling N-1 (ghcr.io answered EOF once) is retried before anything
# starts, so it does not fail the upgrade test.
# shellcheck source=scripts/ci/retry.sh
. "$REPO/scripts/ci/retry.sh"
retry dc pull --quiet
retry docker pull --quiet "$HA_IMAGE"

dc up --no-start ingest-stream
docker run -d --name "$HA" --network "${COMPOSE_PROJECT_NAME}_egress" --network-alias ha \
  -v "$REPO/packages/hacore/tests/contract/ha-config:/config" "$HA_IMAGE" >/dev/null
# Onboarding is a test helper outside the images (ADR 107 point 4), mounted only here; it
# works with the image of the previous release as well.
token=$(dc run --rm --no-deps -T -v "$REPO/testing:/opt/xomtra-testing:ro" \
  -e PYTHONPATH=/opt/xomtra-testing ingest-stream python -c \
  "from xomtra_testing.onboarding import onboard; print(onboard('http://ha:8123').user_token)" | tail -n 1)
echo "::add-mask::$token"
{
  echo "XOMTRA_HA_URL=http://ha:8123"
  echo "XOMTRA_HA_TOKEN=$token"
  echo "XOMTRA_STREAM_FLUSH_SECONDS=5"
} >> "$COMPOSE_DIR/.env"

# Set by users of older versions; the port it published is gone (ADR 161).
echo "XOMTRA_DAGSTER_BIND=127.0.0.1" >> "$COMPOSE_DIR/.env"

SERVICES="mcp admin ingest-stream dagster-daemon dagster-webserver"
# shellcheck disable=SC2086
dc up -d --wait --wait-timeout 300 $SERVICES
dc exec -T dagster-daemon xomtra-ingest sync
dc exec -T dagster-daemon xomtra-ingest backfill --start 1d
dc exec -T dagster-daemon xomtra-ingest catalog
dc exec -T dagster-daemon xomtra-ingest correlations
dc exec -T dagster-daemon xomtra-ingest anomalies
sleep 10 # the stream commits its buffer (XOMTRA_STREAM_FLUSH_SECONDS)

# A user with a role and a token of that user, as the admin GUI stores them.
psql_audit() { dc exec -T postgres psql -v ON_ERROR_STOP=1 -qtA -U postgres -d audit -c "$1"; }
psql_audit "INSERT INTO access.ha_user (ha_user_id, name, role) VALUES ('up-user', 'upgrade', 'xomtra.Reader')"
psql_audit "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal) VALUES ('up', sha256('xmt_upgrade_token'), 'upgrade', 'upgrade test', 'xomtra.Admin', 'ha:up-user')"
psql_audit "INSERT INTO audit.tool_call (ts, tool, decision, outcome) VALUES (now(), 'upgrade', 'allowed', 'ok')"
psql_audit "INSERT INTO analysis.finding_dismissal (finding_type, entity_id, reason) VALUES ('correlation', 'sensor.upgrade_test', 'upgrade test')"
audit_before=$(psql_audit "SELECT count(*) FROM audit.tool_call")
# A finding of the previous version, whatever the short history of the CI Home Assistant
# lets the analyses find: the upgrade must keep it with its id (ADR 101 point 5).
dc exec -T dagster-daemon python - <<'SENTINEL'
from hacore import lake

con = lake.connect(lake.LakeSettings.from_env())
con.execute(
    "INSERT INTO lake.catalog.finding (finding_id, finding_type, entity_id, "
    "related_entity_id, score, window_days, detected_at) VALUES "
    "('upgrade-sentinel', 'correlation', 'sensor.upgrade_test', 'sensor.upgrade_other', "
    "0.9, 30, now())"
)
print("sentinel finding written")
SENTINEL
# A 0700 tree in mcp-data owned by the previous uid, for the migration of ADR 107 point 5.
dc exec -T mcp sh -c 'mkdir -p /data/upgrade-seed/x && touch /data/upgrade-seed/x/f &&
  chmod 700 /data/upgrade-seed /data/upgrade-seed/x'
dc exec -T dagster-daemon python - < "$REPO/scripts/ci/upgrade_snapshot.py" | tail -n 1 > "$WORK/before.json"
cat "$WORK/before.json" | cut -c1-400

# 2. The upgrade as docs/setup/docker.md describes it: the new compose directory over the
# old one and `up -d` on the running stack; .env and volumes stay. (Without a stop, so
# that a service compose does not recreate keeps its old configuration, as it would for
# a user.)
cp -a "$REPO/deploy/compose/." "$COMPOSE_DIR/"
sed -i -E '/^XOMTRA_(MCP|INGEST|CADDY)_IMAGE=/d' "$COMPOSE_DIR/.env"
{
  echo "XOMTRA_MCP_IMAGE=$NEW_MCP"
  echo "XOMTRA_INGEST_IMAGE=$NEW_INGEST"
} >> "$COMPOSE_DIR/.env"
# shellcheck disable=SC2086
dc up -d --wait --wait-timeout 300 $SERVICES
dc logs --no-color migrate ducklake-init

# 3. What must hold after the upgrade.
dc run --rm --no-deps migrate status # exits 1 unless audit and ops are at this code's version
expected_lake=$(dc exec -T dagster-daemon python -c \
  "from hacore.migrations import lake; print(lake.LATEST)" | tail -n 1)
dc exec -T dagster-daemon python - < "$REPO/scripts/ci/upgrade_snapshot.py" | tail -n 1 > "$WORK/after.json"
python3 "$REPO/scripts/ci/upgrade_compare.py" "$WORK/before.json" "$WORK/after.json" "$expected_lake"
test "$(psql_audit "SELECT count(*) FROM audit.tool_call WHERE tool = 'upgrade'")" = 1
test "$(psql_audit "SELECT count(*) FROM audit.tool_call")" -ge "$audit_before"
test "$(psql_audit "SELECT count(*) FROM analysis.finding_dismissal WHERE entity_id = 'sensor.upgrade_test'")" = 1
dc exec -T mcp python - <<'PY'
from xomtra_mcp.config import Settings
from xomtra_mcp.tokens import PostgresTokenStore, token_hash

store = PostgresTokenStore(Settings().audit_dsn)
info = store.verify(token_hash("xmt_upgrade_token"))
assert info is not None and info.effective_role == "xomtra.Reader", info
print("token of the previous version works, role", info.effective_role)
PY
dc exec -T admin python -c \
  "import urllib.request as u; assert u.urlopen('http://127.0.0.1:8100/healthz').status == 200"
# The test helpers (onboarding, client without the allowlist) are not in the images
# (ADR 107 point 4).
# Each service must answer "missing": a failed exec does not count as proof.
for module in xomtra_testing hacore.onboarding hacore.testing; do
  for service in mcp dagster-daemon; do
    found=$(dc exec -T "$service" python -c \
      "import importlib.util as u; print('missing' if u.find_spec('$module') is None else 'found')" |
      tail -n 1)
    test "$found" = missing || { echo "$module in $service: $found" >&2; exit 1; }
  done
done
# ADR 107 point 5: MCP and admin run as their own uid, MCP reads only its own file of the
# secrets volume, and secrets-init gave the old mcp-data volume to the new uid.
test "$(dc exec -T mcp id -u)" = 10003
test "$(dc exec -T admin id -u)" = 10004
dc exec -T mcp sh -c 'test -r /secrets/mcp.env && test -e /secrets/admin.env &&
  test -e /secrets/ingest.env && ! test -r /secrets/admin.env && ! test -r /secrets/ingest.env'
dc exec -T mcp sh -c 'test "$(stat -c %u /data)" = 10003 && touch /data/.upgrade-check && rm /data/.upgrade-check'
# Content of the previous version (a 0700 tree of 10001) was migrated, not only /data.
test "$(dc exec -T mcp stat -c %u /data/upgrade-seed/x/f)" = 10003
# ADR 107 point 2: outside its loopback SeaweedFS listens only on S3 (8333) and its gRPC
# (18333). An allowlist of the sockets in LISTEN, so that a new listener after an update
# of SeaweedFS fails here.
dc exec -T seaweedfs sh -c 'cat /proc/net/tcp; cat /proc/net/tcp6 2>/dev/null || true' | python3 -c '
import sys
allowed = {8333, 18333}
def loopback(addr):  # 127.0.0.0/8 (Docker DNS: 127.0.0.11), ::1, ::ffff:127.x
    if len(addr) == 8:
        return addr.endswith("7F")
    return addr == "00000000000000000000000001000000" or (
        addr.startswith("0000000000000000FFFF0000") and addr.endswith("7F"))
open_ports = set()
for line in sys.stdin:
    f = line.split()
    if len(f) > 3 and f[3] == "0A":  # LISTEN
        addr, port = f[1].rsplit(":", 1)
        if not loopback(addr):
            open_ports.add(int(port, 16))
assert open_ports, "no listener found outside the loopback (S3 must listen)"
assert open_ports <= allowed, f"SeaweedFS listens outside the loopback on {sorted(open_ports - allowed)}"
print("SeaweedFS listens outside the loopback only on", sorted(open_ports))
'
# ADR 107 point 2: MCP reads the lake of N-1 as ducklake_reader with the read-only S3
# identity; neither the catalog nor the object storage takes a write from it.
dc exec -T mcp python - <<'PY'
import os

import duckdb
from hacore.lake import LakeSettings, connect

settings = LakeSettings.from_env()
assert settings.pg_user == "ducklake_reader", settings.pg_user
con = connect(settings, read_only=True)
tables = con.execute(
    "SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = 'lake'"
).fetchall()
assert tables, "MCP sees no table of the lake"
# A table with rows: a DELETE on an empty table writes nothing and would prove nothing.
counts = {
    (s, t): con.execute(f'SELECT count(*) FROM lake."{s}"."{t}"').fetchone()[0] for s, t in tables
}
(schema, table), rows = max(counts.items(), key=lambda kv: kv[1])
assert rows > 0, "no table of the lake has rows"
print("MCP reads the lake as ducklake_reader:", len(tables), "tables;", f"{schema}.{table}", rows, "rows")
writer = connect(settings)  # without DuckDB's read only: the permissions must refuse
for sql in (
    f'DELETE FROM lake."{schema}"."{table}"',
    f'DROP TABLE lake."{schema}"."{table}"',
    f'CREATE TABLE lake."{schema}".adr107_probe AS SELECT 1 AS x',
):
    try:
        writer.execute(sql)
    except duckdb.Error as err:
        # A DELETE may stop at the object storage (delete file) before the catalog.
        msg = str(err).lower()
        assert "permission denied" in msg or "403" in msg or "access denied" in msg, err
        print("the lake refuses MCP:", sql.split()[0], type(err).__name__)
    else:
        raise SystemExit(f"MCP changed the lake: {sql}")
check = connect(settings, read_only=True)
assert check.execute(f'SELECT count(*) FROM lake."{schema}"."{table}"').fetchone()[0] == rows
import socket

# Master, volume server and filer have no authentication: from MCP only S3 answers.
socket.create_connection(("seaweedfs", 8333), timeout=5).close()  # control: S3 answers
for port in (9333, 19333, 8080, 18080, 8888, 18888):
    try:
        socket.create_connection(("seaweedfs", port), timeout=5).close()
    except ConnectionRefusedError:
        continue
    raise SystemExit(f"MCP reaches seaweedfs:{port} (no authentication there)")
print("from MCP, SeaweedFS answers only on S3")
bucket = os.environ["XOMTRA_S3_BUCKET"]
try:
    writer.execute(f"COPY (SELECT 1 AS x) TO 's3://{bucket}/adr107-mcp-write.parquet'")
except duckdb.Error as err:
    assert "403" in str(err) or "denied" in str(err).lower(), err
    print("object storage refuses MCP:", type(err).__name__)
else:
    raise SystemExit("MCP wrote into the object storage")
PY
# ADR 161: the Dagster UI has no sign-in, so it has no published port and answers in the
# admin network only, not to MCP; nor may MCP's database roles open Dagster's database.
ui=$(dc ps -q dagster-webserver)
test -z "$(docker port "$ui")" || { echo "the Dagster UI has a published port" >&2; exit 1; }
dc exec -T admin python -c \
  "import urllib.request as u; assert u.urlopen('http://dagster-webserver:3000/admin/dagster/server_info', timeout=10).status == 200"
ui_addresses=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$ui")
test "$(echo "$ui_addresses" | wc -w)" -eq 2
# shellcheck disable=SC2086
dc exec -T mcp python - dagster-webserver $ui_addresses <<'PY'
import os
import socket
import sys

import psycopg2
from hacore.lake import LakeSettings
from psycopg2.extensions import make_dsn
from xomtra_mcp.config import Settings

for host in sys.argv[1:]:
    try:
        socket.create_connection((host, 3000), timeout=5).close()
    except OSError as err:
        print("MCP does not reach the Dagster UI:", type(err).__name__)
    else:
        raise SystemExit(f"MCP reaches the Dagster UI at {host}")
lake = LakeSettings.from_env()
dsns = [
    make_dsn(
        host=lake.pg_host, user=lake.pg_user, password=lake.pg_password, dbname=lake.pg_db
    ),
    Settings().audit_dsn,
]
for dsn in dsns:
    psycopg2.connect(dsn, connect_timeout=5).close()  # control: its own database opens
    for db in ("dagster", "sqlmesh", "ops"):
        try:
            psycopg2.connect(dsn, dbname=db, connect_timeout=5).close()
        except psycopg2.OperationalError as err:
            assert "CONNECT privilege" in str(err), err
        else:
            raise SystemExit(f"MCP opened the database {db}")
print("MCP opens neither dagster, sqlmesh nor ops")
PY
# Ingest listens on no TCP port outside its loopback.
for service in ingest-stream dagster-daemon; do
  dc exec -T "$service" python - <<'PY'
def loopback(addr):
    return addr.endswith("7F") if len(addr) == 8 else (
        addr == "00000000000000000000000001000000"
        or (addr.startswith("0000000000000000FFFF0000") and addr.endswith("7F")))


for name in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        lines = open(name).read().splitlines()[1:]
    except FileNotFoundError:
        continue
    for f in map(str.split, lines):
        addr, port = f[1].rsplit(":", 1)
        assert f[3] != "0A" or loopback(addr), f"listens on port {int(port, 16)}"
print("no listener outside the loopback")
PY
done
# A clean restart after the migration (ADR 107 condition 9) changes nothing.
rerun=$(dc run --rm --no-deps secrets-init 2>&1) # set -e: a failure stops the script
echo "$rerun" | tail -n 2
if echo "$rerun" | grep -q "Owner of"; then
  echo "secrets-init changed owners again on a later start" >&2
  exit 1
fi
# shellcheck disable=SC2086
dc up -d --wait --wait-timeout 300 --force-recreate $SERVICES
test "$(dc exec -T mcp id -u)" = 10003
# The analyses run on the upgraded data.
dc exec -T dagster-daemon xomtra-ingest sync
dc exec -T dagster-daemon xomtra-ingest catalog
dc exec -T dagster-daemon xomtra-ingest correlations
echo "Upgrade $PREV_TAG -> this checkout: OK"

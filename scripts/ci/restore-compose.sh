#!/usr/bin/env bash
# Restore test of the compose installation (ADR 103): this checkout and its images with
# data of a throwaway Home Assistant, a hot and a cold backup, and each restored into an
# empty machine. The commands are the blocks of docs/setup/backup.md, run as written
# there, so the guide is what is tested. They find the project "xomtra" and work in
# $HOME: refuses to start where an xomtra is installed.
#
#   XOMTRA_MCP_IMAGE=xomtra-mcp:ci XOMTRA_INGEST_IMAGE=xomtra-ingest:ci \
#   XOMTRA_CADDY_IMAGE=xomtra-caddy:ci HA_IMAGE=homeassistant/home-assistant:<version> \
#   scripts/ci/restore-compose.sh
set -euo pipefail
: "${XOMTRA_MCP_IMAGE:?}" "${XOMTRA_INGEST_IMAGE:?}" "${XOMTRA_CADDY_IMAGE:?images of this checkout}"
: "${HA_IMAGE:?Home Assistant image}"
REPO=$(cd "$(dirname "$0")/../.." && pwd)
GUIDE=$REPO/docs/setup/backup.md
if [ -n "$(docker ps -aq --filter label=com.docker.compose.project=xomtra)" ] ||
  [ -n "$(docker volume ls -q --filter label=com.docker.compose.project=xomtra)" ]; then
  echo "xomtra is installed on this machine: this test would delete it" >&2
  exit 1
fi
IMAGES=$(env | grep -E '^XOMTRA_(MCP|INGEST|CADDY)_IMAGE=')
# Only .env may name the images: the restore has to bring it back.
unset XOMTRA_MCP_IMAGE XOMTRA_INGEST_IMAGE XOMTRA_CADDY_IMAGE COMPOSE_PROJECT_NAME

WORK=$(mktemp -d)
HA=xomtra-restore-ha
COMPOSE_DIR=$WORK/xomtra/deploy/compose
dc() { docker compose --project-directory "$COMPOSE_DIR" "$@"; }
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then dc logs --no-color 2>/dev/null | tail -n 300 || true; fi
  docker rm -f "$HA" >/dev/null 2>&1 || true
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  # The files of the backups belong to root.
  docker run --rm -v "$WORK:/w" --entrypoint rm "$HA_IMAGE" -rf /w/xomtra-backup || true
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT

block() { # HEADING [BACKUP]: runs the first bash block under that heading of the guide
  local text
  text=$(awk -v h="$1" '
    !code && /^#+ / { on = ($0 == h) }
    on && /^```bash$/ { code = 1; next }
    code && /^```$/ { exit }
    code' "$GUIDE")
  test -n "$text" || { echo "no block under '$1' in $GUIDE" >&2; exit 1; }
  echo "--- $1"
  # Every line in one argument: commands of the block cannot read the rest as their input.
  HOME=$WORK bash -c "${text//<date>/${2:-}}" </dev/null
}
unpack() { # like the archive of a release: without .env
  mkdir -p "$COMPOSE_DIR"
  cp -a "$REPO/deploy/compose/." "$COMPOSE_DIR/"
  rm -f "$COMPOSE_DIR/.env"
  # The only difference from an installation: no published port. 443 is taken on some
  # runners, and nothing here connects from outside.
  printf 'services:\n  caddy:\n    ports: !reset []\n' > "$COMPOSE_DIR/compose.override.yaml"
}
newest() { basename "$(find "$WORK/xomtra-backup" -mindepth 1 -maxdepth 1 -type d | sort | tail -n 1)"; }
psql_q() { dc exec -T postgres psql -v ON_ERROR_STOP=1 -qtA -U postgres -d "$1" -c "$2"; } # DB SQL
lake_check() { dc exec -T dagster-daemon python - "$@" < "$REPO/scripts/ci/restore_check.py"; }
lake_sql() { # SQL: prints the first value
  dc exec -T dagster-daemon python - "$1" <<'PY' | tail -n 1
import sys

from hacore import lake

row = lake.connect(lake.LakeSettings.from_env()).execute(sys.argv[1]).fetchone()
print(row[0] if row else "")
PY
}
ca() { dc exec -T caddy sha256sum /data/caddy/pki/authorities/local/root.crt; }
SERVICES="mcp admin ingest-stream dagster-daemon dagster-webserver caddy"
up() {
  # shellcheck disable=SC2086
  dc up -d --wait --wait-timeout 300 $SERVICES
}

# shellcheck source=scripts/ci/retry.sh
. "$REPO/scripts/ci/retry.sh"
retry docker pull --quiet "$HA_IMAGE"
retry docker pull --quiet "$(sed -n 's/^RCLONE=//p' "$GUIDE" | head -n 1)"

# 1. An installation connected to Home Assistant on the setup page, as a user does it.
unpack
{ echo "$IMAGES"; echo "XOMTRA_STREAM_FLUSH_SECONDS=5"; } > "$COMPOSE_DIR/.env"
chmod 600 "$COMPOSE_DIR/.env"
retry dc pull --quiet postgres seaweedfs
up
docker run -d --name "$HA" --network xomtra_egress --network-alias ha \
  -v "$REPO/packages/hacore/tests/contract/ha-config:/config" "$HA_IMAGE" >/dev/null
token=$(dc run --rm --no-deps -T -v "$REPO/testing:/opt/xomtra-testing:ro" \
  -e PYTHONPATH=/opt/xomtra-testing ingest-stream python -c \
  "from xomtra_testing.onboarding import onboard; print(onboard('http://ha:8123').user_token)" | tail -n 1)
echo "::add-mask::$token"
code=$(dc exec -T admin xomtra-admin setup-link | grep -o 'code=[A-Z0-9-]*' | cut -d= -f2)
dc exec -T -e CODE="$code" -e HA_TOKEN="$token" admin python - <<'PY'
import os
import urllib.parse
import urllib.request

form = {"code": os.environ["CODE"], "url": "http://ha:8123", "token": os.environ["HA_TOKEN"]}
data = urllib.parse.urlencode(form).encode()
page = urllib.request.urlopen("http://127.0.0.1:8100/admin/setup", data=data).read().decode()
assert "Home Assistant is connected." in page, page
PY
dc exec -T dagster-daemon xomtra-ingest sync
dc exec -T dagster-daemon xomtra-ingest backfill --start 1d
dc exec -T dagster-daemon xomtra-ingest catalog
psql_q audit "INSERT INTO access.ha_user (ha_user_id, name, role) VALUES ('re-user', 'restore', 'xomtra.Reader')"
psql_q audit "INSERT INTO access.token (id, token_hash, owner, description, role, user_principal) VALUES ('re', sha256('xmt_restore_token'), 'restore', 'restore test', 'xomtra.Admin', 'ha:re-user')"
psql_q audit "INSERT INTO audit.tool_call (ts, tool, decision, outcome) VALUES (now(), 'restore', 'allowed', 'ok')"
psql_q audit "INSERT INTO analysis.finding_dismissal (finding_type, entity_id, reason) VALUES ('correlation', 'sensor.restore_test', 'restore test')"
# A table with a delete file, not only data files.
lake_sql "CREATE TABLE lake.main.restore_deletes AS SELECT range AS x FROM range(1000)"
lake_sql "DELETE FROM lake.main.restore_deletes WHERE x % 3 = 0"
sleep 10 # the stream commits its buffer
ca_before=$(ca)
cp -p "$COMPOSE_DIR/.env" "$WORK/env.before"
before=$(lake_check save | tail -n 1)
echo "$before" | cut -c1-400

# 2. A hot backup while a table grows: with the files copied before the catalog, the
# restored catalog would name files that are missing.
lake_sql "CREATE TABLE lake.main.restore_writer AS SELECT 0 AS x"
dc exec -d dagster-daemon python -c '
import os
from hacore import lake
con = lake.connect(lake.LakeSettings.from_env())
x = 0
while not os.path.exists("/tmp/restore-writer.stop"):
    x += 1
    con.execute("INSERT INTO lake.main.restore_writer VALUES (?)", [x])'
rows() { lake_sql "SELECT count(*) FROM lake.main.restore_writer"; }
for _ in $(seq 1 30); do [ "$(rows)" -gt 1 ] && break; sleep 1; done
first=$(rows)
block "## Hot backup (xomtra keeps running)"
hot=$(newest)
last=$(rows)
dc exec -T dagster-daemon touch /tmp/restore-writer.stop
sleep 3
test "$first" -gt 1 && test "$last" -gt "$first" ||
  { echo "nothing was written during the hot backup ($first, $last rows)" >&2; exit 1; }
# 3. A cold backup in a directory of its own (the name has the minute).
while [ "$(date +%F-%H%M)" = "$hot" ]; do sleep 2; done
total=$(rows)
block "## Cold backup (simplest)"
cold=$(newest)
test "$cold" != "$hot"
# Only the owner may read the two backups: they hold every key.
# The lake files below lake/ are as private as that directory.
exposed=$(find "$WORK/xomtra-backup" -maxdepth 2 -perm /077)
test -z "$exposed" || { echo "other users can read: $exposed" >&2; exit 1; }
# What the restored installations must not have: it shows that they come from the backup.
up
lake_sql "CREATE TABLE lake.main.after_backup AS SELECT 1 AS x"
psql_q audit "INSERT INTO audit.tool_call (ts, tool, decision, outcome) VALUES (now(), 'after_backup', 'allowed', 'ok')"

restored() { # HEADING BACKUP: deletes the installation, restores it and checks it
  docker network disconnect -f xomtra_egress "$HA"
  dc down -v
  test -z "$(docker volume ls -q --filter label=com.docker.compose.project=xomtra)"
  rm -rf "$WORK/xomtra"
  unpack
  echo "XOMTRA_NEWS=false" > "$COMPOSE_DIR/.env" # settings made after the backup are kept aside
  block "$1" "$2"
  cmp "$WORK/env.before" "$COMPOSE_DIR/.env"
  grep -qx "XOMTRA_NEWS=false" "$COMPOSE_DIR/.env.before-restore"
  docker network connect --alias ha xomtra_egress "$HA"
  up
  lake_check check "$before"
  test "$(lake_sql "SELECT count(*) FROM duckdb_tables() WHERE database_name = 'lake' AND table_name = 'after_backup'")" = 0
  test "$(psql_q audit "SELECT count(*) FROM audit.tool_call WHERE tool = 'after_backup'")" = 0
  test "$(psql_q audit "SELECT count(*) FROM audit.tool_call WHERE tool = 'restore'")" = 1
  test "$(psql_q audit "SELECT count(*) FROM analysis.finding_dismissal WHERE entity_id = 'sensor.restore_test'")" = 1
  test "$(ca)" = "$ca_before"
  dc run --rm --no-deps -T migrate status
  dc exec -T mcp python - <<'PY'
from hacore.lake import LakeSettings, connect
from xomtra_mcp.config import Settings
from xomtra_mcp.tokens import PostgresTokenStore, token_hash

info = PostgresTokenStore(Settings().audit_dsn).verify(token_hash("xmt_restore_token"))
assert info is not None and info.effective_role == "xomtra.Reader", info
con = connect(LakeSettings.from_env(), read_only=True)
assert con.execute("SELECT count(*) FROM lake.main.restore_writer").fetchone()[0] > 0
print("the token of the backup works and MCP reads the lake")
PY
  # With the token of Home Assistant from the backup, which its settings key decrypts:
  # .env holds none. SQLMesh goes on from its restored state.
  dc exec -T dagster-daemon xomtra-ingest sync
  dc exec -T dagster-daemon xomtra-ingest catalog
}

refused() { # HEADING BACKUP: a restore never writes over the data of an installation
  local out
  if out=$(block "$1" "$2" 2>&1); then
    echo "the restore ran over existing data" >&2
    exit 1
  fi
  grep -q "Data of an xomtra are still here" <<<"$out" || { echo "$out" >&2; exit 1; }
}

restored "### Restore a hot backup" "$hot"
got=$(rows)
echo "table written during the hot backup: $first to $last rows, $got restored"
test "$got" -ge "$first" && test "$got" -le "$last"
refused "### Restore a hot backup" "$hot"

restored "### Restore a cold backup" "$cold"
test "$(rows)" -ge "$total"
refused "### Restore a cold backup" "$cold"
echo "Restore of a hot and a cold backup: OK"

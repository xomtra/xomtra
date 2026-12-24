#!/usr/bin/env bash
# Restore test of the Home Assistant add-on (ADR 103): /data packed the way the Supervisor
# packs a cold backup (add-on stopped, without the backup_exclude of config.yaml) and
# unpacked into the empty /data of another machine. Tokens, settings, audit and secrets
# must be back and the add-on must start a new lake, because the backup has none. No Home
# Assistant runs here: loading the history again is not tested.
#
#   scripts/ci/restore-addon.sh xomtra-addon:ci
set -euo pipefail
IMAGE=${1:?image of this checkout}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
WORK=$(mktemp -d)
NAME=xomtra-addon-restore
NET=xomtra-restore-hassio
mkdir "$WORK/old" "$WORK/new" "$WORK/backup"
cat >"$WORK/old/options.json" <<'JSON'
{"log_level": "info", "states_retention_days": 90, "statistics_5min_retention_days": 90,
 "statistics_hour_retention_days": 1825}
JSON
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker logs "$NAME" 2>&1 | tail -n 120 || true; fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker run --rm -v "$WORK:/w" --entrypoint find "$IMAGE" /w -mindepth 1 -delete || true
  rm -rf "$WORK"
  exit "$status"
}
trap cleanup EXIT
docker network create --subnet 172.30.32.0/23 "$NET" >/dev/null

start() { # DATA DIRECTORY
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker run -d --name "$NAME" --network "$NET" --ip 172.30.33.5 -p 127.0.0.1:18002:8000 \
    -v "$1:/data" -e SUPERVISOR_TOKEN=restore-test -e TZ=Europe/Prague "$IMAGE" >/dev/null
  i=0
  until curl -fsS http://127.0.0.1:18002/healthz >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -gt 90 ]; then echo "the add-on did not become healthy" >&2; exit 1; fi
    sleep 2
  done
}
psql_q() { # DB SQL
  docker exec "$NAME" sh -c '. /data/secrets.env && PGPASSWORD=$POSTGRES_PASSWORD psql -v ON_ERROR_STOP=1 -qtA -h 127.0.0.1 -U postgres -d "$1" -c "$2"' sh "$1" "$2"
}
lake_py() { # Python on stdin with the lake, as the worker
  docker exec -i "$NAME" sh -c '. xomtra-env && cd /tmp && HOME=/tmp XOMTRA_SECRETS_FILE=/run/xomtra-secrets/ingest.env s6-setuidgid xomtra python3 -'
}

start "$WORK/old"
lake_py <<'PY'
from hacore.lake import LakeSettings, connect

connect(LakeSettings.from_env()).execute("CREATE TABLE lake.main.before_backup AS SELECT 42 AS x")
PY
psql_q audit "INSERT INTO access.token (id, token_hash, owner, description, role) VALUES ('re', sha256('xmt_restore_token'), 'restore', 'restore test', 'xomtra.Reader')"
psql_q audit "INSERT INTO audit.tool_call (ts, tool, decision, outcome) VALUES (now(), 'restore', 'allowed', 'ok')"
psql_q audit "INSERT INTO analysis.finding_dismissal (finding_type, entity_id, reason) VALUES ('correlation', 'sensor.restore_test', 'restore test')"
secrets=$(docker exec "$NAME" sh -c 'md5sum </data/secrets.env')
docker stop --time 60 "$NAME" >/dev/null

# The Supervisor leaves out what PurePath.match() finds, a directory with all it holds.
excludes=$(awk '/^backup_exclude:/ { on = 1; next } on && /^  - / { print $2; next } { on = 0 }' \
  "$REPO/addon/xomtra/config.yaml")
test -n "$excludes"
docker run --rm -i --network none -v "$WORK/old:/data:ro" -v "$WORK/backup:/backup" \
  -e EXCLUDES="$excludes" --entrypoint python3 "$IMAGE" - <<'PY'
import os
import tarfile
from pathlib import PurePath

excludes = os.environ["EXCLUDES"].split()


def keep(item: tarfile.TarInfo) -> tarfile.TarInfo | None:
    return None if any(PurePath("/", item.name).match(e) for e in excludes) else item


with tarfile.open("/backup/data.tar.gz", "w:gz") as tar:
    tar.add("/data", arcname="data", filter=keep)
with tarfile.open("/backup/data.tar.gz") as tar:
    names = tar.getnames()
assert "data/secrets.env" in names and "data/postgres/PG_VERSION" in names, names[:50]
assert not [n for n in names if n.endswith(".parquet")], "the lake is in the backup"
print("backup without", excludes, "has", len(names), "entries")
PY
docker run --rm --network none -v "$WORK/new:/data" -v "$WORK/backup:/backup:ro" \
  --entrypoint tar "$IMAGE" -xpzf /backup/data.tar.gz -C / data

start "$WORK/new"
# (Not `grep -q`: it would end docker logs early, a failure under pipefail.)
docker logs "$NAME" 2>&1 | grep 'The lake is missing' ||
  { echo "the add-on did not notice that the lake is missing" >&2; exit 1; }
test "$secrets" = "$(docker exec "$NAME" sh -c 'md5sum </data/secrets.env')"
test "$(psql_q audit "SELECT role FROM access.token WHERE id = 're' AND token_hash = sha256('xmt_restore_token')")" = xomtra.Reader
test "$(psql_q audit "SELECT count(*) FROM audit.tool_call WHERE tool = 'restore'")" = 1
test "$(psql_q audit "SELECT count(*) FROM analysis.finding_dismissal WHERE entity_id = 'sensor.restore_test'")" = 1
lake_py <<'PY'
from hacore.lake import LakeSettings, connect
from hacore.migrations import lake

con = connect(LakeSettings.from_env())
tables = {t for (t,) in con.execute("SELECT table_name FROM duckdb_tables()").fetchall()}
assert "before_backup" not in tables, tables
assert lake.current_version(con, "lake") == lake.LATEST
con.execute("CREATE TABLE lake.main.after_restore AS SELECT 1 AS x")
assert con.execute("SELECT x FROM lake.main.after_restore").fetchall() == [(1,)]
print("a new lake, schema version", lake.LATEST)
PY
docker exec "$NAME" /command/s6-svstat /run/service/worker | grep '^up'
echo "Restore of the add-on's backup: OK"

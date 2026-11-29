#!/usr/bin/env bash
# Upgrade smoke test of the Home Assistant add-on (ADR 101): the add-on image of the
# previous release (N-1) on a /data volume like the Supervisor's, a table in the lake
# and a token, then the image of this checkout on the same /data. Checks that the
# migrations ran and the data, the token and the secrets stayed.
#
#   scripts/ci/upgrade-addon.sh xomtra-addon:ci [vX.Y.Z]
set -euo pipefail
IMAGE=${1:?image of this checkout}
REPO=$(cd "$(dirname "$0")/../.." && pwd)
PREV_TAG=${2:-$(git -C "$REPO" ls-remote --tags --refs origin 'v*' | awk -F/ '{print $3}' |
  grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | sort -V | tail -n 1)}
PREV_IMAGE=ghcr.io/xomtra/xomtra-addon-amd64:${PREV_TAG#v}
echo "Upgrade of the add-on from $PREV_IMAGE to $IMAGE"

DATA=$(mktemp -d)
NAME=xomtra-addon-upgrade
NET=xomtra-upgrade-hassio
cat >"$DATA/options.json" <<'JSON'
{"log_level": "info", "states_retention_days": 90, "statistics_5min_retention_days": 90,
 "statistics_hour_retention_days": 1825}
JSON
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then docker logs "$NAME" 2>&1 | tail -n 120 || true; fi
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
  docker run --rm -v "$DATA:/data" --entrypoint rm "$IMAGE" -rf /data/postgres /data/lake \
    >/dev/null 2>&1 || true
  exit "$status"
}
trap cleanup EXIT
docker network create --subnet 172.30.32.0/23 "$NET" >/dev/null

start() { # image
  docker rm -f "$NAME" >/dev/null 2>&1 || true
  docker run -d --name "$NAME" --network "$NET" --ip 172.30.33.5 -p 127.0.0.1:18001:8000 \
    -v "$DATA:/data" -e SUPERVISOR_TOKEN=upgrade-test -e TZ=Europe/Prague "$1" >/dev/null
  i=0
  until curl -fsS http://127.0.0.1:18001/healthz >/dev/null 2>&1; do
    i=$((i + 1))
    if [ "$i" -gt 90 ]; then echo "$1 did not become healthy" >&2; exit 1; fi
    sleep 2
  done
  echo "$1 healthy after ~$((i * 2)) s"
}
psql_q() { # DB SQL
  docker exec "$NAME" sh -c '. /data/secrets.env && PGPASSWORD=$POSTGRES_PASSWORD psql -v ON_ERROR_STOP=1 -qtA -h 127.0.0.1 -U postgres -d "$1" -c "$2"' sh "$1" "$2"
}
lake_py() {
  docker exec -i "$NAME" sh -c '. xomtra-env && cd /data/home && HOME=/data/home s6-setuidgid xomtra python3 -'
}

start "$PREV_IMAGE"
lake_py <<'PY'
from hacore.lake import LakeSettings, connect
connect(LakeSettings.from_env()).execute("CREATE TABLE lake.upgrade_kept AS SELECT 42 AS x")
PY
psql_q audit "INSERT INTO access.token (id, token_hash, owner, description, role) VALUES ('up', sha256('xmt_upgrade_token'), 'upgrade', 'upgrade test', 'xomtra.Reader')"
secrets=$(docker exec "$NAME" md5sum /data/secrets.env)
docker stop "$NAME" >/dev/null

start "$IMAGE"
test "$secrets" = "$(docker exec "$NAME" md5sum /data/secrets.env)"
latest() { # COMPONENT: the schema version of the code in the image
  docker exec "$NAME" sh -c '. xomtra-env && python3 -c "from hacore import migrations; print(migrations.load(\"$1\").latest)"' sh "$1"
}
for c in audit ops; do
  test "$(psql_q "$c" "SELECT max(version) FROM xomtra_schema WHERE component = '$c'")" = "$(latest "$c")"
done
test "$(psql_q audit "SELECT role FROM access.token WHERE id = 'up'")" = xomtra.Reader
lake_py <<'PY'
from hacore.lake import LakeSettings, connect
from hacore.migrations import lake

con = connect(LakeSettings.from_env())
assert con.execute("SELECT x FROM lake.upgrade_kept").fetchall() == [(42,)]
assert lake.current_version(con, "lake") == lake.LATEST, lake.current_version(con, "lake")
print("lake kept, schema version", lake.LATEST)
PY
docker exec "$NAME" /command/s6-svstat /run/service/worker | grep -q '^up'
echo "Add-on upgrade $PREV_TAG -> $IMAGE: OK"

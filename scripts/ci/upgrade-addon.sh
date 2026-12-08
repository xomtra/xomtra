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
PREV_TAG=${2:-$("$REPO/scripts/ci/previous-release.sh" "$REPO")}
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
lake_py() { # [USER [SECRETS FILE [CATALOG ROLE]]]: Python on stdin with the lake (default: the worker)
  docker exec -i "$NAME" sh -c '. xomtra-env && cd /tmp && HOME=/tmp XOMTRA_SECRETS_FILE=/run/xomtra-secrets/$2.env XOMTRA_LAKE_PG_USER=$3 s6-setuidgid "$1" python3 -' \
    sh "${1:-xomtra}" "${2:-ingest}" "${3:-ducklake}"
}

# The check is required for every pull request (ADR 101): a dropped connection to
# ghcr.io while pulling N-1 is retried, so it does not fail the upgrade test.
retry() { local n=1; until "$@"; do [ "$n" -ge 3 ] && return 1; echo "retry $n: $*" >&2; sleep $((n * 15)); n=$((n + 1)); done; }
retry docker pull --quiet "$PREV_IMAGE"
start "$PREV_IMAGE"
lake_py <<'PY'
from hacore.lake import LakeSettings, connect
connect(LakeSettings.from_env()).execute("CREATE TABLE lake.upgrade_kept AS SELECT 42 AS x")
PY
psql_q audit "INSERT INTO access.token (id, token_hash, owner, description, role) VALUES ('up', sha256('xmt_upgrade_token'), 'upgrade', 'upgrade test', 'xomtra.Reader')"
secrets=$(docker exec "$NAME" sh -c 'md5sum </data/secrets.env')
secret_lines=$(docker exec "$NAME" sh -c 'wc -l </data/secrets.env')
# FastMCP's state in the shared home moves to the MCP server's own (ADR 107 point 3).
docker exec "$NAME" sh -c 'mkdir -p /data/home/fastmcp && echo seed >/data/home/fastmcp/upgrade-seed && chown -R xomtra:xomtra /data/home/fastmcp'
docker stop "$NAME" >/dev/null

start "$IMAGE"
# The secrets of N-1 stay as they were; this version only appends new ones (ADR 107
# point 2: the password of ducklake_reader).
test "$secrets" = "$(docker exec "$NAME" sh -c "head -n $secret_lines /data/secrets.env | md5sum")"
docker exec "$NAME" grep -q '^DUCKLAKE_READER_PG_PASSWORD=' /data/secrets.env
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

# ADR 107 points 2 and 3: the MCP server (own user, only its own secrets, the catalog as
# ducklake_reader like its run script) reads the lake written by N-1 but can change
# neither the catalog nor the files; the admin GUI (the worker's user) can.
docker exec "$NAME" grep -q 'XOMTRA_LAKE_PG_USER=ducklake_reader' /etc/s6-overlay/s6-rc.d/mcp/run
test "$(docker exec "$NAME" stat -c %u /data/mcp/fastmcp/upgrade-seed)" = 10003
docker exec "$NAME" test ! -e /data/home/fastmcp
lake_py xomtra-mcp mcp ducklake_reader <<'PY'
import duckdb
from hacore.lake import LakeSettings, connect

con = connect(LakeSettings.from_env(), read_only=True)
assert con.execute("SELECT x FROM lake.upgrade_kept").fetchall() == [(42,)]
for sql in ("INSERT INTO lake.upgrade_kept VALUES (1)", "DROP TABLE lake.upgrade_kept"):
    try:
        writer = connect(LakeSettings.from_env())  # without DuckDB's read only
        writer.execute(sql)
    except duckdb.Error as err:
        assert "permission denied" in str(err).lower(), err
        print("MCP cannot change the lake:", sql.split()[0], type(err).__name__)
    else:
        raise SystemExit(f"the MCP server changed the lake: {sql}")
PY
# Its file has no password of the catalog owner: the owner role is refused.
lake_py xomtra-mcp mcp ducklake <<'PY'
import duckdb
from hacore.lake import LakeSettings, connect

try:
    connect(LakeSettings.from_env(), read_only=True)
except duckdb.Error as err:
    assert "password authentication failed" in str(err), err
    print("MCP cannot sign in as the catalog owner:", type(err).__name__)
else:
    raise SystemExit("the MCP server signed in as the catalog owner")
PY
lake_py xomtra admin <<'PY'
from hacore.lake import LakeSettings, connect

con = connect(LakeSettings.from_env())
con.execute("INSERT INTO lake.upgrade_kept VALUES (43)")
assert sorted(con.execute("SELECT x FROM lake.upgrade_kept").fetchall()) == [(42,), (43,)]
print("admin GUI writes into the lake of N-1")
PY
# R2 of the review of #171: the admin GUI wipes a lake the worker wrote to while running
# (ADR 096). It runs as the worker's user for this reason (DuckDB makes directories 0755),
# so this guards the decision against a later split of the two uids.
lake_py <<'PY'
from hacore.lake import LakeSettings, connect

connect(LakeSettings.from_env()).execute(
    "CREATE TABLE lake.upgrade_new AS SELECT range AS x FROM range(10)"
)
PY
lake_py xomtra admin <<'PY'
from hacore import lake
from hacore.lake import LakeSettings, connect

con = connect(LakeSettings.from_env())
lake.wipe(con)
print("admin GUI wiped the lake")
PY
# (The services write their health check table again at once: count the dropped tables.)
left=$(docker exec "$NAME" find /data/lake -path '*upgrade_*' -name '*.parquet' | wc -l)
test "$left" -eq 0 || { echo "$left Parquet files of dropped tables left" >&2; exit 1; }
echo "Add-on upgrade $PREV_TAG -> $IMAGE: OK"

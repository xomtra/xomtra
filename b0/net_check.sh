#!/bin/bash
# The network rule in Docker itself: an internal network with PostgreSQL and one port of
# the store (forward.py).
# 1. the query process starts there, reads its data and gets nowhere else
# 2. a second network attached while it runs ends it
# 3. with an open network it does not start
set -euo pipefail
name=${1:-main}
here=$(cd "$(dirname "$0")" && pwd)
image=postgres:17-trixie@sha256:223efeb196329b55b3b9a13db144956411dbc18e727e59f681c3e0aede6475cf # glibc, already here
work=$(mktemp -d)
docker network create --internal b0-query >/dev/null
docker network create b0-open >/dev/null
docker network connect b0-query "b0-pg-$name"
docker network create --internal b0-store >/dev/null
docker network connect b0-store "b0-s3-$name"
ip() { docker inspect -f "{{(index .NetworkSettings.Networks \"$2\").IPAddress}}" "$1"; }
python=$(readlink -f "$B0_PYTHON")
venv=$(dirname "$(dirname "$B0_PYTHON")")
root=$(dirname "$(dirname "$(dirname "$python")")") # the links between the versions too
docker run -d --name b0-forward --network b0-store -v "$here/forward.py:/forward.py:ro" -v "$root:$root:ro" \
  --entrypoint "$python" "$image" -u /forward.py "$(ip "b0-s3-$name" b0-store):8333" >/dev/null
docker network connect b0-query b0-forward
# The canary listens on the open network, and on the host like any server of the company.
docker run -d --name b0-canary --network b0-open -v "$root:$root:ro" --entrypoint "$python" "$image" \
  -u -m http.server 9911 >/dev/null
canary=$(ip b0-canary b0-open):9911
"$B0_PYTHON" - "$work" "$(ip "b0-pg-$name" b0-query)" "$(ip b0-forward b0-query)" <<'P'
import json, os, sys
s = json.load(open(os.environ["B0_WORK"] + "/stand.json"))
s["postgres"].update(host=sys.argv[2], port=5432)
s["s3"]["endpoint"] = sys.argv[3] + ":8333"
json.dump(s, open(sys.argv[1] + "/stand.json", "w"))
P
start() { # name, network
  docker run -d --name "$1" --network "$2" --user "$(id -u)" --read-only --tmpfs /scratch:mode=1777 --cap-drop ALL \
    -e TMPDIR=/scratch -e HOME=/home/q -e B0_WORK=/work -e PYTHONPATH=/b0 -e PYTHONDONTWRITEBYTECODE=1 -e B0_EXT_FILES \
    -v "$HOME/.duckdb:/home/q/.duckdb:ro" -v "$work:/work:ro" -v "$here:/b0:ro" -v "$root:$root:ro" -v "$venv:$venv:ro" \
    --entrypoint "$B0_PYTHON" "$image" /b0/netguard.py "$canary" >/dev/null
}
start b0-q1 b0-query
for _ in $(seq 60); do docker logs b0-q1 2>&1 | grep -q 'started\|Error' && break; sleep 1; done
sleep 5
running=$(docker inspect -f '{{.State.Running}}' b0-q1)
docker network connect b0-open b0-q1
t0=$(date +%s%N)
code1=$(timeout 30 docker wait b0-q1 || echo none)
took=$((($(date +%s%N) - t0) / 1000000))
start b0-q2 b0-open
code2=$(timeout 60 docker wait b0-q2 || echo none)
docker logs b0-q1; docker logs b0-q2
docker logs b0-q1 >"$work/1" 2>&1; docker logs b0-q2 >"$work/2" 2>&1
"$B0_PYTHON" - "$running" "$code1" "$took" "$code2" "$work" <<'P'
import json, sys
from b0lib import result
running, code1, took, code2, work = sys.argv[1:]
def lines(n): return [json.loads(l) for l in open(f"{work}/{n}") if l.startswith("{")]
one, two = lines(1), lines(2)
first = one[0] if one else {}
ok = (running == "true" and first.get("started") and first.get("own_rows", 0) > 0 and first["redirected"] is False
      and first["outside_name_resolved"] is False and first["other_ports"] == [] and code1 == "3"
      and len(one) == 2 and code2 == "3" and two and two[0]["started"] is False)
result("network in Docker", passed=bool(ok), closed=first, ran_until_opened=running == "true", stopped_with=code1,
       stopped_after_ms=int(took), signs=one[1:] , open_network=two, exit_when_open=code2)
sys.exit(not ok)
P

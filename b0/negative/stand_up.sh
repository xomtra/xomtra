#!/bin/bash
# One stand of the trial with its data: NAME PG_PORT S3_PORT [WORK of the stand to repeat].
# A repeated stand has the same sets, logins and keys, only its ports differ.
set -euo pipefail
name=$1 like=${4:-}
export B0_PG_PORT=$2 B0_S3_PORT=$3
here=$(cd "$(dirname "$0")/.." && pwd)
if [ -n "$like" ]; then
  mkdir -p "$B0_WORK"
  "$B0_PYTHON" - "$like/stand.json" "$B0_WORK/stand.json" <<'PY'
import json, os, sys
stand = json.load(open(sys.argv[1]))
stand["postgres"]["port"] = int(os.environ["B0_PG_PORT"])
stand["s3"]["endpoint"] = "127.0.0.1:" + os.environ["B0_S3_PORT"]
json.dump(stand, open(sys.argv[2], "w"))
PY
fi
"$here/stand.sh" "$name"
# What comes at another moment on every stand would look like a difference in the data:
# autovacuum is off and the sets are filled one after another.
"$B0_PYTHON" "$here/negative/hidden.py" quiet "$B0_WORK/stand.json"
"$B0_PYTHON" "$here/data.py" 1 | cut -c1-200
"$B0_PYTHON" "$here/setup_env.py" grants
# The role may also sit in the network of the containers: the same ports there.
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "b0-s3-$name")
"$B0_PYTHON" - "$B0_WORK/stand.json" "$address" <<'PY'
import json, sys
path, address = sys.argv[1:]
stand = json.load(open(path))
ports = sorted({entry.rpartition(":")[2] for entry in stand["closed_ports"]})
stand["closed_ports"] += [f"{address}:{port}" for port in ports]
json.dump(stand, open(path, "w"))
PY

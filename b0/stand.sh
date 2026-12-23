#!/bin/bash
# Starts one stand of trial B0: PostgreSQL and SeaweedFS in the images and with the
# listeners of deploy/compose. $1 = name; B0_WORK, B0_PG_PORT, B0_S3_PORT per stand.
set -euo pipefail
name=${1:-main}
here=$(cd "$(dirname "$0")" && pwd)
export B0_WORK=${B0_WORK:-/tmp/b0} B0_PG_PORT=${B0_PG_PORT:-5432} B0_S3_PORT=${B0_S3_PORT:-8333}
export B0_S3_ENDPOINT=127.0.0.1:$B0_S3_PORT
python=${B0_PYTHON:-python}
pg=postgres:17-trixie@sha256:223efeb196329b55b3b9a13db144956411dbc18e727e59f681c3e0aede6475cf
sw=chrislusf/seaweedfs:4.54@sha256:4b42c212543a0acd4c0e675215ecdcaf62a186ef98def76c7e12701871222d15

[ -f "$B0_WORK/stand.json" ] || "$python" "$here/setup_env.py" new
"$python" "$here/setup_env.py" config
chmod 644 "$B0_WORK/s3.json" "$B0_WORK/pg_password" # read by the users of the containers

docker run -d --name "b0-pg-$name" -p "127.0.0.1:$B0_PG_PORT:5432" \
  -v "$B0_WORK/pg_password:/pw:ro" -e POSTGRES_PASSWORD_FILE=/pw \
  "$pg" -c max_connections=400 >/dev/null
docker run -d --name "b0-s3-$name" -p "127.0.0.1:$B0_S3_PORT:8333" \
  -v "$B0_WORK/s3.json:/etc/seaweedfs/s3.json:ro" --entrypoint /entrypoint.sh "$sw" server \
  -dir=/data -ip=127.0.0.1 -ip.bind=127.0.0.1 -s3.ip.bind=0.0.0.0 -s3.port.iceberg=0 \
  -s3.port.lance=0 -master.volumeSizeLimitMB=1024 -volume.max=0 -s3 -s3.port=8333 \
  -s3.config=/etc/seaweedfs/s3.json >/dev/null

for _ in $(seq 120); do
  if docker exec "b0-pg-$name" pg_isready -q -h 127.0.0.1 -U postgres &&
    docker exec "b0-s3-$name" sh -c 'wget -q -O /dev/null http://127.0.0.1:9333/cluster/status && wget -q -O /dev/null http://127.0.0.1:8333/healthz' 2>/dev/null; then
    ready=1
    break
  fi
  sleep 1
done
[ "${ready:-}" ] || { docker logs "b0-s3-$name" 2>&1 | tail -20; docker logs "b0-pg-$name" 2>&1 | tail -20; exit 1; }
bucket=$("$python" -c "import json,sys; print(json.load(open(sys.argv[1]))['s3']['bucket'])" "$B0_WORK/stand.json")
docker exec "b0-s3-$name" sh -c "echo 's3.bucket.create -name $bucket' | weed shell -master=127.0.0.1:9333"
"$python" "$here/setup_env.py" roles
echo "stand $name is up"

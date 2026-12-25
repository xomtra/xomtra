#!/bin/sh
# Idempotently creates the lake bucket. Runs in the network of the seaweedfs container:
# the master listens on its loopback only (ADR 107 point 2).
set -eu
: "${S3_BUCKET:?}"
MASTER=127.0.0.1:9333
exists() { echo "s3.bucket.list" | weed shell -master="$MASTER" 2>/dev/null |
  awk -v b="$S3_BUCKET" '$1 == b { found = 1 } END { exit !found }'; }
# Right after a restart the filer may not have joined the master yet: the list is empty
# then and creating an existing bucket fails, which would keep the whole stack from
# starting. Neither answer counts until one of them succeeds.
i=0
until exists; do
  if echo "s3.bucket.create -name $S3_BUCKET" | weed shell -master="$MASTER"; then
    echo "bucket $S3_BUCKET created"
    exit 0
  fi
  i=$((i + 1))
  [ "$i" -lt 10 ] || { echo "bucket $S3_BUCKET neither found nor created" >&2; exit 1; }
  sleep "${RETRY_DELAY:-3}"
done
echo "bucket $S3_BUCKET exists"

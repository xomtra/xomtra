#!/bin/sh
# Idempotently creates the lake bucket. Runs in the network of the seaweedfs container:
# the master listens on its loopback only (ADR 107 point 2).
set -eu
: "${S3_BUCKET:?}"
MASTER=127.0.0.1:9333
if echo "s3.bucket.list" | weed shell -master="$MASTER" 2>/dev/null | grep -qw "$S3_BUCKET"; then
  echo "bucket $S3_BUCKET exists"
else
  echo "s3.bucket.create -name $S3_BUCKET" | weed shell -master="$MASTER"
  echo "bucket $S3_BUCKET created"
fi

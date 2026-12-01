#!/bin/sh
# Renders the S3 identity config from environment variables (so that keys never live in
# the repository or in the container command line) and starts SeaweedFS.
set -eu
: "${S3_ACCESS_KEY:?}" "${S3_SECRET_KEY:?}" "${S3_READ_ACCESS_KEY:?}" "${S3_READ_SECRET_KEY:?}"
umask 077
mkdir -p /etc/seaweedfs
cat > /etc/seaweedfs/s3.json <<JSON
{
  "identities": [
    {
      "name": "xomtra",
      "credentials": [{"accessKey": "${S3_ACCESS_KEY}", "secretKey": "${S3_SECRET_KEY}"}],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    },
    {
      "name": "xomtra-reader",
      "credentials": [{"accessKey": "${S3_READ_ACCESS_KEY}", "secretKey": "${S3_READ_SECRET_KEY}"}],
      "actions": ["Read", "List"]
    }
  ]
}
JSON
chown -R seaweed:seaweed /etc/seaweedfs 2>/dev/null || true
# Master, volume server and filer have no authentication: they listen on the loopback
# only, so that from the backend network (MCP) the lake is reachable through S3 alone,
# with the rights of the identity (ADR 107 point 2). The Iceberg and Lance endpoints of
# the S3 gateway are not used: off. seaweedfs-init shares this
# container's network to create the bucket.
exec /entrypoint.sh server \
  -dir=/data \
  -ip=127.0.0.1 \
  -ip.bind=127.0.0.1 \
  -s3.ip.bind=0.0.0.0 \
  -s3.port.iceberg=0 \
  -s3.port.lance=0 \
  -master.volumeSizeLimitMB=1024 \
  -volume.max=0 \
  -s3 \
  -s3.port=8333 \
  -s3.config=/etc/seaweedfs/s3.json

#!/bin/bash
# Second layer under ask(): the user of the query process reaches PostgreSQL and the object
# store and nothing else, so a redirected secret leads nowhere. Needs root, for a throwaway
# machine only. $1 = user to create; prints nothing, exits 0 when the rules are in place.
set -euo pipefail
user=${1:-b0query}
pg=${B0_PG_PORT:-5432} s3=${B0_S3_PORT:-8333}
id "$user" >/dev/null 2>&1 || sudo useradd -r -M "$user"
for t in iptables ip6tables; do
  [ "$t" = iptables ] && sudo $t -A OUTPUT -m owner --uid-owner "$user" -d 127.0.0.1 -p tcp -m multiport --dports "$pg,$s3" -j ACCEPT
  sudo $t -A OUTPUT -m owner --uid-owner "$user" -j REJECT
done

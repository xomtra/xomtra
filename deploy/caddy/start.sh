#!/bin/sh
# Picks the Caddy configuration of the access mode (ADR 056) and checks its settings,
# so that a missing value fails here with a clear message instead of inside Caddy.
#   XOMTRA_ACCESS_MODE=public (default): public host, ACME DNS-01. With the Home Assistant
#     sign-in and XOMTRA_PUBLIC_REACH=direct written in .env, the MCP and OAuth endpoints
#     are open to any client (ADR 126 E); otherwise they stay behind CLAUDE_IP_RANGES.
#   XOMTRA_ACCESS_MODE=local: LAN only, Caddy's local CA, no internet exposure.
set -eu
# Compose edition (ADR 077): values derived at start (the server's LAN address).
if [ -n "${XOMTRA_SECRETS_FILE:-}" ] && [ -r "$XOMTRA_SECRETS_FILE" ]; then
  set -a
  . "$XOMTRA_SECRETS_FILE"
  set +a
fi
# XOMTRA_PUBLIC_REACH=none|direct replaces XOMTRA_ACCESS_MODE=local|public (ADR 126
# O17, hacore/reach.py); the former names are accepted as reaches too.
reach=${XOMTRA_PUBLIC_REACH:-}
old=${XOMTRA_ACCESS_MODE:-}
case $reach in
  none | local) mode=local ;;
  direct | public) mode=public ;;
  "")
    # Neither set: refused rather than guessed (fail-closed); compose always sets one.
    if [ -z "$old" ]; then
      echo "Set XOMTRA_PUBLIC_REACH (none or direct) in .env" >&2
      exit 1
    fi
    mode=$old ;;
  tunnel)
    echo "XOMTRA_PUBLIC_REACH=tunnel is not supported yet, use none or direct" >&2
    exit 1 ;;
  *)
    echo "XOMTRA_PUBLIC_REACH must be none or direct, not '$reach'" >&2
    exit 1 ;;
esac
if [ -n "$reach" ] && [ -n "$old" ] && [ "$old" != "$mode" ]; then
  echo "XOMTRA_PUBLIC_REACH=$reach and XOMTRA_ACCESS_MODE=$old contradict each other: keep one of them in .env (local = none, public = direct)" >&2
  exit 1
fi
need() {
  for name in "$@"; do
    eval "value=\${$name:-}"
    if [ -z "$value" ]; then
      echo "XOMTRA_PUBLIC_REACH=${reach:-$mode} requires $name (set it in .env)" >&2
      exit 1
    fi
  done
}
case $mode in
  public)
    need XOMTRA_PUBLIC_HOST ACME_EMAIL CLOUDFLARE_API_TOKEN ADMIN_CIDR
    # Opened only for exactly the Home Assistant sign-in and the new name written in
    # .env: an upgrade with XOMTRA_ACCESS_MODE=public keeps the filter until the owner
    # writes XOMTRA_PUBLIC_REACH=direct (no opening without a switch; fail-closed).
    if [ "${XOMTRA_AUTH_MODE:-}" = ha ] && [ "${XOMTRA_PUBLIC_REACH_WRITTEN:-}" = direct ]; then
      if [ -n "${CLAUDE_IP_RANGES:-}" ]; then
        echo "CLAUDE_IP_RANGES is ignored: /mcp is open to any OAuth client (ADR 126)" >&2
      fi
      echo "/mcp, /token, /register, /revoke and /.well-known answer any client;" \
        "connectors get data only after confirmation with the pairing code (ADR 126 E)" >&2
      XOMTRA_MCP_FROM="0.0.0.0/0 ::/0"
    else
      if [ "${XOMTRA_AUTH_MODE:-}" = ha ]; then
        echo "/mcp answers only CLAUDE_IP_RANGES; write XOMTRA_PUBLIC_REACH=direct in" \
          ".env to open it to any OAuth client (ADR 126 E)" >&2
      fi
      need CLAUDE_IP_RANGES
      XOMTRA_MCP_FROM=$CLAUDE_IP_RANGES
    fi
    export XOMTRA_MCP_FROM
    config=/etc/caddy/Caddyfile ;;
  local)
    need XOMTRA_LOCAL_HOST LAN_CIDR ADMIN_CIDR
    config=/etc/caddy/Caddyfile.local ;;
  *)
    echo "XOMTRA_ACCESS_MODE must be local or public, not '$mode'" >&2
    exit 1 ;;
esac
exec caddy run --config "$config" --adapter caddyfile

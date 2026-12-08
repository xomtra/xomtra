# shellcheck shell=bash
# Sourced by the upgrade tests (ADR 101): retry COMMAND... runs the command up to
# RETRY_ATTEMPTS times (default 3), waiting RETRY_DELAY seconds times the attempt in
# between (default 15: 15 s, then 30 s), and returns 1 when every attempt failed. Only for
# steps where a failure can be a dropped connection, like pulling an image.
retry() {
  local n=1 attempts=${RETRY_ATTEMPTS:-3} delay=${RETRY_DELAY:-15}
  until "$@"; do
    if [ "$n" -ge "$attempts" ]; then
      echo "retry: $* failed $n times" >&2
      return 1
    fi
    echo "retry $n: $*" >&2
    sleep $((n * delay))
    n=$((n + 1))
  done
}

#!/usr/bin/env bash
# Probe candidate public endpoints for the 'small' database on tmpcf2.
# Tries TCP reachability + a Redis PING against each candidate.
set -u
PASS="${REDIS_PASS:?REDIS_PASS env var required (broker password for small)}"
PORT="${REDIS_PORT:-15290}"
CANDIDATES=(
  "35.205.171.192"                                       # sentinel A record
  "redis-${PORT}.reca.gcp.paquerette.com"                # broker-advertised
  "small-${PORT}.db.reca.gcp.paquerette.com"             # tmpcf1 hack pattern
  "api.reca.gcp.paquerette.com"                          # sentinel hostname
)
for target in "${CANDIDATES[@]}"; do
  echo "=== $target:$PORT ==="
  # TCP probe with 5s timeout
  if timeout 5 bash -c ">/dev/tcp/$target/$PORT" 2>/dev/null; then
    echo "  TCP: open"
  else
    echo "  TCP: closed/timeout"
    continue
  fi
  # Plaintext PING
  echo -n "  PING (no TLS): "
  redis-cli -h "$target" -p "$PORT" -a "$PASS" --no-auth-warning -t 5 PING 2>&1 | head -1
  # TLS PING
  echo -n "  PING (TLS):    "
  redis-cli --tls --insecure -h "$target" -p "$PORT" -a "$PASS" --no-auth-warning -t 5 PING 2>&1 | head -1
done

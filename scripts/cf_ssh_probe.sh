#!/usr/bin/env bash
# Run DNS + TCP probes from INSIDE the TAS app container via `cf ssh`.
# Requires: cf already logged-in and targeted; reads .env from cwd to login if not.
set -eu

APP_NAME="${APP_NAME:-redis-connectivity-check}"

if ! cf target >/dev/null 2>&1; then
  : "${TAS_API_URL:?TAS_API_URL required}"
  : "${TAS_USER:?TAS_USER required}"
  : "${TAS_PASS:?TAS_PASS required}"
  : "${TAS_ORG:?TAS_ORG required}"
  : "${TAS_SPACE:?TAS_SPACE required}"
  cf api "$TAS_API_URL" --skip-ssl-validation >/dev/null
  cf auth "$TAS_USER" "$TAS_PASS" >/dev/null
  cf target -o "$TAS_ORG" -s "$TAS_SPACE" >/dev/null
fi

# The probe script that runs inside the app instance. Single-quoted heredoc
# so no host-side shell expansion happens — every $var is resolved in-app.
REMOTE_SCRIPT='
DB_PORT=${DB_PORT:-15290}
SEN_PORT=${SEN_PORT:-8001}
echo "=== Inside app: hostname=$(hostname) ==="
echo
echo "--- /etc/resolv.conf ---"
cat /etc/resolv.conf 2>/dev/null || echo "(unreadable)"
echo
probe() {
  local h=$1 p=$2
  echo "--- $h:$p ---"
  getent hosts "$h" 2>&1 | head -1 || echo "  DNS: NXDOMAIN"
  if timeout 5 bash -c ">/dev/tcp/$h/$p" 2>/dev/null; then
    echo "  TCP $p: OPEN"
  else
    echo "  TCP $p: closed/timeout/dns-fail"
  fi
}
# DB port probes
for h in redis-15290.reca.gcp.paquerette.com \
         api.reca.gcp.paquerette.com \
         small-15290.db.reca.gcp.paquerette.com \
         10.68.3.8; do
  probe "$h" "$DB_PORT"
done
echo
# Sentinel port probes
for h in api.reca.gcp.paquerette.com 35.205.171.192; do
  probe "$h" "$SEN_PORT"
done
'

echo "=== cf ssh $APP_NAME ==="
cf ssh "$APP_NAME" -c "bash -lc '$REMOTE_SCRIPT'"

#!/usr/bin/env bash
# Probe candidate TAS API endpoints: DNS resolution + HTTPS reachability.
set -u
HOSTS=(
  api.sys.tmpcf1.pcf.qa.redislabs.com
  api-redis.sys.tmpcf1.pcf.qa.redislabs.com
  login.sys.tmpcf1.pcf.qa.redislabs.com
)
for h in "${HOSTS[@]}"; do
  echo "=== $h ==="
  ips=$(getent hosts "$h" 2>/dev/null | awk '{print $1}')
  if [[ -z "$ips" ]]; then
    ips=$(host "$h" 2>/dev/null | awk '/has address/ {print $4}')
  fi
  echo "  DNS: ${ips:-no-resolution}"
  curl -sk -o /tmp/_probe_body -w "  HTTP %{http_code}  time=%{time_total}s\n" \
       --max-time 7 "https://$h/v2/info"
  body=$(head -c 200 /tmp/_probe_body 2>/dev/null)
  if [[ -n "$body" ]]; then
    echo "  body: $body"
  fi
done

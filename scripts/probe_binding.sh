#!/usr/bin/env bash
# Probe the service binding details and run two PING tests:
#   1. against the broker-supplied host (K8s internal -> expected DNS fail)
#   2. against the external endpoint small.db.reca.gcp.paquerette.com:15711
# Output is mirrored both to stdout and to /workspace/probe_output.log so that
# the host can read the result regardless of terminal state.
set +e
exec > >(tee /workspace/probe_output.log) 2>&1

cf api "$TAS_API_URL" --skip-ssl-validation >/dev/null 2>&1
cf auth "$TAS_USER" "$TAS_PASS" >/dev/null 2>&1
cf target -o "$TAS_ORG" -s "$TAS_SPACE" >/dev/null 2>&1

APP_GUID=$(cf app redis-connectivity-check --guid)
BINDING=$(cf curl "/v3/service_credential_bindings?app_guids=$APP_GUID" | jq -r '.resources[0].guid')
DETAILS=$(cf curl "/v3/service_credential_bindings/$BINDING/details")
echo "=== Binding credentials (jq view) ==="
echo "$DETAILS" | jq '.credentials | {host, port, password, sentinel_addrs, sentinel_port, ip_list}'

PWD_VAL=$(echo "$DETAILS" | jq -r '.credentials.password')
HOST_VAL=$(echo "$DETAILS" | jq -r '.credentials.host')
PORT_VAL=$(echo "$DETAILS" | jq -r '.credentials.port')
echo
echo "Password length: ${#PWD_VAL}"
echo "Password sha256: $(printf %s "$PWD_VAL" | sha256sum | cut -c1-16)"
echo
echo "=== Test 1: broker-supplied host (expect DNS fail) ==="
timeout 6 redis-cli -h "$HOST_VAL" -p "$PORT_VAL" -a "$PWD_VAL" --no-auth-warning -t 5 PING 2>&1
echo
echo "=== Test 2: external endpoint small.db.reca.gcp.paquerette.com:15711 ==="
timeout 6 redis-cli -h small.db.reca.gcp.paquerette.com -p 15711 -a "$PWD_VAL" --no-auth-warning -t 5 PING 2>&1
echo
echo "=== Test 3: SET/GET/DEL on external endpoint ==="
timeout 8 redis-cli -h small.db.reca.gcp.paquerette.com -p 15711 -a "$PWD_VAL" --no-auth-warning -t 5 SET probe:host:test ok 2>&1
timeout 6 redis-cli -h small.db.reca.gcp.paquerette.com -p 15711 -a "$PWD_VAL" --no-auth-warning -t 5 GET probe:host:test 2>&1
timeout 6 redis-cli -h small.db.reca.gcp.paquerette.com -p 15711 -a "$PWD_VAL" --no-auth-warning -t 5 DEL probe:host:test 2>&1
echo
echo "=== DONE ==="

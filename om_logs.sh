#!/usr/bin/env bash
# Run inside the docker container.
# Uses OPS_MANAGER_URL / OPS_MANAGER_USER / OPS_MANAGER_PASS from .env.
set +e

: "${OPS_MANAGER_URL:?OPS_MANAGER_URL required}"
: "${OPS_MANAGER_USER:?OPS_MANAGER_USER required}"
: "${OPS_MANAGER_PASS:?OPS_MANAGER_PASS required}"

# om reads OM_TARGET / OM_USERNAME / OM_PASSWORD
export OM_TARGET="$OPS_MANAGER_URL"
export OM_USERNAME="$OPS_MANAGER_USER"
export OM_PASSWORD="$OPS_MANAGER_PASS"
export OM_SKIP_SSL_VALIDATION=true

hr() { printf '\n============================================================\n%s\n============================================================\n' "$*"; }

hr "1) Ops Manager / TAS / Director versions"
om -k curl -s -p /api/v0/info | jq .
om -k curl -s -p /api/v0/diagnostic_report 2>/dev/null | jq '{added_products: .added_products, stemcell_assignments}' 2>/dev/null

hr "2) Deployed products (find redis tile)"
om -k deployed-products

hr "3) Staged products (also lists pending tiles)"
om -k staged-products

hr "4) Recent installations (apply changes history)"
om -k installations

hr "5) Last FAILED installation - full log dumped to /workspace/install_5.log"
om -k installation-log --id 5 > /workspace/install_5.log 2>&1
wc -l /workspace/install_5.log

hr "5a) ERROR / FAILED / Exit code lines from install 5"
grep -nE "Error:|FAILED|Exit code|exit code|stderr|smoke[- ]test|nats|service_broker_smoke|broker[- _]registrar|broker[- _]deregistrar|did not (register|deregister)|connection refused|certificate|x509|timeout|HTTP/1.1\" 5[0-9]{2}|status: 5[0-9]{2}" /workspace/install_5.log | tail -120

hr "5b) Last 80 lines of failed install (final error context)"
tail -80 /workspace/install_5.log

hr "6) Currently RUNNING installation (id=6) tail"
om -k installation-log --id 6 > /workspace/install_6.log 2>&1
wc -l /workspace/install_6.log
tail -40 /workspace/install_6.log

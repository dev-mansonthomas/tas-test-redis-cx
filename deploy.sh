#!/usr/bin/env bash
# Single-entry deployment of the redis-connectivity-check app to TAS 6.0.10.
# When invoked from the host it builds the Docker image (if needed) and
# re-executes itself inside the container. When already inside the container
# (IN_CONTAINER=1) it runs the actual CF deploy. Safe to re-run.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

IMAGE_TAG="${IMAGE_TAG:-tas-redis-check:dev}"

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }

# ---------- Host mode: build image, then re-exec inside the container ----------
if [[ "${IN_CONTAINER:-0}" != "1" ]]; then
    if ! command -v docker >/dev/null 2>&1; then
        echo "ERROR: docker is required on the host." >&2
        exit 1
    fi
    if [[ ! -f .env ]]; then
        echo "ERROR: .env not found in $SCRIPT_DIR" >&2
        exit 1
    fi

    needs_build=0
    if [[ "${REBUILD:-0}" == "1" ]]; then
        needs_build=1
    elif ! docker image inspect "$IMAGE_TAG" >/dev/null 2>&1; then
        needs_build=1
    else
        # Rebuild if any tracked source file is newer than the image
        img_ts=$(docker image inspect -f '{{.Created}}' "$IMAGE_TAG")
        img_epoch=$(date -j -f "%Y-%m-%dT%H:%M:%S" "${img_ts%.*}" +%s 2>/dev/null \
                    || date -d "$img_ts" +%s 2>/dev/null || echo 0)
        for f in Dockerfile requirements.txt requirements-dev.txt app.py deploy.sh; do
            [[ -f "$f" ]] || continue
            f_epoch=$(stat -f %m "$f" 2>/dev/null || stat -c %Y "$f")
            if (( f_epoch > img_epoch )); then needs_build=1; break; fi
        done
    fi

    if (( needs_build )); then
        step "docker build -t $IMAGE_TAG ."
        docker build -t "$IMAGE_TAG" .
    else
        step "Image $IMAGE_TAG is up to date — skipping build (set REBUILD=1 to force)"
    fi

    step "Re-executing deploy.sh inside the container"
    exec docker run --rm -it \
        -e IN_CONTAINER=1 \
        --env-file .env \
        -v "$SCRIPT_DIR":/workspace -w /workspace \
        "$IMAGE_TAG" bash ./deploy.sh "$@"
fi

# ---------- Container mode: actual CF deploy ----------
# .env is already injected via --env-file, but reload to be safe when run manually.
if [[ -f .env ]]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

: "${TAS_API_URL:?TAS_API_URL is required}"
: "${TAS_USER:?TAS_USER is required}"
: "${TAS_PASS:?TAS_PASS is required}"
: "${TAS_ORG:=france-travail}"
: "${TAS_SPACE:=space}"
: "${APP_NAME:=redis-connectivity-check}"

# Strip protocol/trailing slash to get a clean host for diagnostics.
tas_host="${TAS_API_URL#http://}"
tas_host="${tas_host#https://}"
tas_host="${tas_host%%/*}"

diagnose_tas_api() {
    local url="$1" host="$2"
    echo
    echo "=========================================================="
    echo "  cf api FAILED — diagnosing $url"
    echo "=========================================================="
    echo "[DNS] resolving $host"
    if getent hosts "$host" >/dev/null 2>&1; then
        getent hosts "$host" | sed 's/^/      /'
    else
        host "$host" 2>&1 | sed 's/^/      /' || true
    fi
    echo "[HTTPS] GET $url/v2/info (skip-tls-verify):"
    curl -sk -o /tmp/_tas_probe.body -D /tmp/_tas_probe.hdr \
         -w "      http=%{http_code}  time=%{time_total}s  size=%{size_download}\n" \
         --max-time 10 "$url/v2/info" || echo "      curl failed (network/timeout)"
    echo "      response headers:"
    head -n 8 /tmp/_tas_probe.hdr 2>/dev/null | sed 's/^/        /' || true
    echo "      response body (first 300 bytes):"
    head -c 300 /tmp/_tas_probe.body 2>/dev/null | sed 's/^/        /'
    echo
    cat <<EOF
Hints:
  * /v2/info should return JSON with "name": "<TAS edition>" + "build" / "version".
  * 404 "Requested route ... does not exist" => the URL is NOT the TAS Cloud
    Controller. On rlpcf-managed foundations the API host is usually
    'api.sys.<env>.pcf.qa.redislabs.com', NOT 'api-redis.sys.<env>...'
    (api-redis.* is the REC peer-config endpoint, a different product).
  * Connection refused / TLS error => check VPN, jumphost, firewall.
  * For tmpcf1 the correct value is:
        TAS_API_URL=https://api.sys.tmpcf1.pcf.qa.redislabs.com
EOF
    echo "=========================================================="
}

step "Probe TAS API reachability before cf api ($tas_host)"
probe_status=$(curl -sk -o /dev/null -w '%{http_code}' --max-time 10 \
                    "${TAS_API_URL%/}/v2/info" || echo "000")
echo "    GET ${TAS_API_URL%/}/v2/info -> HTTP $probe_status"
if [[ "$probe_status" != "200" ]]; then
    diagnose_tas_api "${TAS_API_URL%/}" "$tas_host"
    echo "Aborting: TAS API /v2/info did not return 200." >&2
    exit 1
fi

step "cf api $TAS_API_URL"
if ! cf api "$TAS_API_URL" --skip-ssl-validation; then
    diagnose_tas_api "${TAS_API_URL%/}" "$tas_host"
    exit 1
fi

step "cf auth as $TAS_USER"
if ! cf auth "$TAS_USER" "$TAS_PASS"; then
    echo
    echo "=========================================================="
    echo "  cf auth FAILED for user '$TAS_USER'"
    echo "=========================================================="
    echo "  * Check TAS_USER / TAS_PASS in .env."
    echo "  * For rlpcf-managed envs, the system user is usually:"
    echo "      TAS_USER=admin  (UAA admin)  OR"
    echo "      TAS_USER=system_services  (UAA system_services client)"
    echo "  * Confirm the credentials with:"
    echo "      python3 -m rlpcf show <env-name>"
    echo "=========================================================="
    exit 1
fi

step "Ensure org '$TAS_ORG'"
if cf org "$TAS_ORG" >/dev/null 2>&1; then
    echo "    org '$TAS_ORG' already exists"
else
    cf create-org "$TAS_ORG"
fi
cf target -o "$TAS_ORG"

step "Ensure space '$TAS_SPACE' in org '$TAS_ORG'"
if cf space "$TAS_SPACE" >/dev/null 2>&1; then
    echo "    space '$TAS_SPACE' already exists"
else
    cf create-space "$TAS_SPACE" -o "$TAS_ORG"
fi
cf target -o "$TAS_ORG" -s "$TAS_SPACE"

step "Resolve apps domain"
if [[ -z "${TAS_DOMAIN:-}" ]]; then
    # `cf domains` columns: name | availability | internal | protocols.
    # Pick the first shared, NON-internal domain (apps.internal is the service-mesh one).
    TAS_DOMAIN=$(cf domains \
        | awk 'NR>3 && tolower($2) == "shared" && tolower($3) != "true" {print $1; exit}')
    if [[ -z "${TAS_DOMAIN:-}" ]]; then
        echo "ERROR: could not auto-discover an external shared domain. Set TAS_DOMAIN in .env." >&2
        cf domains >&2
        exit 1
    fi
    echo "    auto-discovered TAS_DOMAIN=$TAS_DOMAIN"
else
    echo "    using TAS_DOMAIN=$TAS_DOMAIN from .env"
    if ! cf domains | awk 'NR>3 {print $1}' | grep -qx "$TAS_DOMAIN"; then
        echo "    domain '$TAS_DOMAIN' not registered on the foundation."
        echo "    Ask the operator to add it, or create a private domain with:"
        echo "      cf create-private-domain $TAS_ORG $TAS_DOMAIN"
        exit 1
    fi
fi

step "cf push --no-start (domain=$TAS_DOMAIN)"
cf push "$APP_NAME" -f manifest.yml --no-start --var "tas_domain=$TAS_DOMAIN"

# ---------- Bind Redis service instances (broker injects creds via VCAP_SERVICES) ----------
bind_cluster() {
    local letter="$1"
    local svc_var="REDIS_${letter}_SERVICE_NAME"
    local tls_var="REDIS_${letter}_TLS"
    local svc="${!svc_var:-}"
    local tls="${!tls_var:-}"
    if [[ -z "$svc" ]]; then
        echo "    cluster $letter: $svc_var empty -> /check/$(echo $letter | tr A-Z a-z) will return 'skipped'"
        return 0
    fi
    if ! cf service "$svc" >/dev/null 2>&1; then
        echo "ERROR: service instance '$svc' (cluster $letter) does not exist in $TAS_ORG/$TAS_SPACE." >&2
        echo "       Create it first, e.g.:" >&2
        echo "       cf create-service redislabs <plan> $svc" >&2
        exit 1
    fi
    if cf services | awk 'NR>3 {print $1}' | grep -qx "$svc" \
       && cf service "$svc" 2>/dev/null | grep -q "bound apps:.*$APP_NAME"; then
        echo "    cluster $letter: '$svc' already bound to $APP_NAME"
    else
        cf bind-service "$APP_NAME" "$svc"
    fi
    cf set-env "$APP_NAME" "$svc_var" "$svc" >/dev/null
    cf set-env "$APP_NAME" "$tls_var" "$tls" >/dev/null
    printf '    cluster %s: bound %s (tls=%s)\n' "$letter" "$svc" "${tls:-broker-default}"
}

step "Bind Redis service instances"
bind_cluster A
bind_cluster B

step "cf start $APP_NAME"
cf start "$APP_NAME"

step "App summary"
cf app "$APP_NAME"

ROUTE=$(cf app "$APP_NAME" | awk '/^routes:/ {print $2; exit}')
if [[ -n "$ROUTE" ]]; then
    echo
    echo "Validate connectivity with:"
    echo "    curl -sk https://${ROUTE}/check | jq"
fi

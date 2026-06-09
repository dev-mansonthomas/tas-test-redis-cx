#!/usr/bin/env bash
# Build a self-contained, cf-pushable tarball for end users.
#
# Output: dist/tas-redis-cx-<version>.tar.gz containing only the files
# strictly needed to `cf push` — no git history, tests, Docker assets,
# or developer tooling.
#
# Usage:
#   scripts/package.sh                # version = git short-sha
#   scripts/package.sh 1.0.0          # explicit version
set -euo pipefail

cd "$(dirname "$0")/.."

VERSION="${1:-$(git rev-parse --short HEAD 2>/dev/null || date -u +%Y%m%d-%H%M%S)}"
PKG_NAME="tas-redis-cx-${VERSION}"
OUT_DIR="dist"
STAGE_DIR="${OUT_DIR}/${PKG_NAME}"
TARBALL="${OUT_DIR}/${PKG_NAME}.tar.gz"

echo "==> Building package ${PKG_NAME}"

# Sanity-check required deployable assets.
required=(app.py bench.py requirements.txt manifest.yml Aptfile
          bin/memtier_benchmark templates/bench.html INSTALL.md)
for f in "${required[@]}"; do
    if [[ ! -e "$f" ]]; then
        echo "ERROR: missing required file '$f'" >&2
        echo "       (run scripts/vendor_memtier.sh if bin/memtier_benchmark is missing)" >&2
        exit 1
    fi
done

# Verify the vendored binary is the Linux ELF, not a macOS Mach-O by accident.
if ! file bin/memtier_benchmark 2>/dev/null | grep -q "ELF 64-bit"; then
    echo "ERROR: bin/memtier_benchmark is not an ELF 64-bit binary." >&2
    echo "       Re-run scripts/vendor_memtier.sh inside a Linux container." >&2
    exit 1
fi

rm -rf "${STAGE_DIR}" "${TARBALL}"
mkdir -p "${STAGE_DIR}/bin" "${STAGE_DIR}/templates"

cp app.py bench.py requirements.txt Aptfile INSTALL.md "${STAGE_DIR}/"
cp bin/memtier_benchmark "${STAGE_DIR}/bin/"
chmod +x "${STAGE_DIR}/bin/memtier_benchmark"
cp templates/bench.html "${STAGE_DIR}/templates/"

# Ship a manifest that is `cf push`-ready for end users:
# - no ((tas_domain)) placeholder: rely on CF default route
# - bind service `small` automatically (end users create it before push)
cat > "${STAGE_DIR}/manifest.yml" <<'EOF'
---
applications:
  - name: redis-connectivity-check
    memory: 256M
    disk_quota: 512M
    instances: 1
    buildpacks:
      - https://github.com/cloudfoundry/apt-buildpack
      - python_buildpack
    command: gunicorn -w 2 -b 0.0.0.0:$PORT --access-logfile - --timeout 90 app:app
    health-check-type: http
    health-check-http-endpoint: /health
    services:
      - small
    env:
      PYTHONUNBUFFERED: "1"
      REDIS_A_SERVICE_NAME: small
EOF

# Stamp a VERSION file so support knows which build is deployed.
printf 'version: %s\nbuilt_at: %s\n' \
    "${VERSION}" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "${STAGE_DIR}/VERSION"

# Pin the gitignore so re-pushing from the unpacked dir behaves sanely.
cat > "${STAGE_DIR}/.cfignore" <<'EOF'
.git
.gitignore
*.log
EOF

tar -C "${OUT_DIR}" -czf "${TARBALL}" "${PKG_NAME}"
size=$(du -h "${TARBALL}" | awk '{print $1}')

echo "==> Wrote ${TARBALL} (${size})"
echo
echo "Contents:"
tar -tzf "${TARBALL}" | sed 's/^/  /'
echo
echo "Recipients: extract, then:"
echo "  tar xzf ${PKG_NAME}.tar.gz"
echo "  cd ${PKG_NAME}"
echo "  cf push   # see INSTALL.md for full procedure"

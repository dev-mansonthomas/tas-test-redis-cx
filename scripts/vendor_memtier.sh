#!/usr/bin/env bash
# Extracts the official memtier_benchmark binary (jammy/amd64) into bin/
# and lists its runtime shared-object dependencies so we know what to put
# in Aptfile for cflinuxfs4 (Ubuntu Jammy 22.04).
#
# Run from the repo root: bash scripts/vendor_memtier.sh
# Re-run after bumping MEMTIER_VERSION to refresh the vendored binary.
set -euo pipefail

MEMTIER_VERSION="${MEMTIER_VERSION:-2.3.0}"
CODENAME="${CODENAME:-jammy}"   # cflinuxfs4 = Ubuntu Jammy 22.04
ARCH="${ARCH:-amd64}"

DEB="memtier-benchmark_${MEMTIER_VERSION}.${CODENAME}_${ARCH}.deb"
URL="https://github.com/RedisLabs/memtier_benchmark/releases/download/${MEMTIER_VERSION}/${DEB}"

TARGET_DIR="bin"
TARGET_BIN="${TARGET_DIR}/memtier_benchmark"

if [[ ! -f "manifest.yml" || ! -f "app.py" ]]; then
  echo "ERROR: run this from the repo root" >&2
  exit 1
fi

mkdir -p "${TARGET_DIR}"
tmp=$(mktemp -d)
trap 'rm -rf "${tmp}"' EXIT

echo "==> Downloading ${DEB}"
curl -fsSL -o "${tmp}/${DEB}" "${URL}"

echo "==> Extracting binary from .deb"
# dpkg-deb is available on Ubuntu hosts; fall back to ar+tar for portability.
if command -v dpkg-deb >/dev/null 2>&1; then
  dpkg-deb -x "${tmp}/${DEB}" "${tmp}/root"
else
  (cd "${tmp}" && ar x "${DEB}")
  mkdir -p "${tmp}/root"
  data_tar=$(ls "${tmp}"/data.tar.* 2>/dev/null | head -1)
  if [[ -z "${data_tar}" ]]; then
    echo "ERROR: no data.tar.* in ${DEB}" >&2; exit 1
  fi
  tar -xf "${data_tar}" -C "${tmp}/root"
fi

src_bin="${tmp}/root/usr/bin/memtier_benchmark"
if [[ ! -x "${src_bin}" ]]; then
  echo "ERROR: memtier_benchmark not found in extracted .deb" >&2
  ls -la "${tmp}/root/usr/bin/" >&2 || true
  exit 1
fi

cp "${src_bin}" "${TARGET_BIN}"
chmod +x "${TARGET_BIN}"
echo "==> Vendored: ${TARGET_BIN} ($(du -h "${TARGET_BIN}" | cut -f1))"

echo
echo "==> Inspecting runtime .so dependencies (via Depends in DEBIAN/control)"
ctrl="${tmp}/control"
mkdir -p "${ctrl}"
if command -v dpkg-deb >/dev/null 2>&1; then
  dpkg-deb -e "${tmp}/${DEB}" "${ctrl}"
else
  ctrl_tar=$(ls "${tmp}"/control.tar.* 2>/dev/null | head -1)
  tar -xf "${ctrl_tar}" -C "${ctrl}"
fi
echo
grep -E '^(Package|Version|Depends|Architecture):' "${ctrl}/control" || true

echo
echo "==> ldd output (best-effort; only meaningful on Linux x86_64)"
if command -v ldd >/dev/null 2>&1; then
  ldd "${TARGET_BIN}" 2>&1 || echo "  (ldd failed — likely cross-arch host like macOS)"
else
  echo "  (no ldd on this host)"
fi

echo
echo "==> Done. Commit bin/memtier_benchmark and review Aptfile against Depends above."

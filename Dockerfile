FROM ubuntu:latest

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1

# Base tooling: Python runtime, network diag tools, certificates, ssh client
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl wget gnupg lsb-release git jq vim less \
        python3 python3-pip python3-venv \
        iputils-ping dnsutils netcat-openbsd telnet traceroute openssl \
        openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Official Redis APT repo (packages.redis.io) — provides the latest redis-tools
RUN curl -fsSL https://packages.redis.io/gpg \
        | gpg --dearmor -o /usr/share/keyrings/redis-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/redis-archive-keyring.gpg] https://packages.redis.io/deb $(lsb_release -cs) main" \
        > /etc/apt/sources.list.d/redis.list \
    && apt-get update && apt-get install -y --no-install-recommends redis-tools \
    && rm -rf /var/lib/apt/lists/* \
    && redis-cli --version

# memtier_benchmark 2.3.0 — official .deb from redis/memtier_benchmark GitHub release
ARG MEMTIER_VERSION=2.3.0
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    codename="$(lsb_release -cs)"; \
    deb="memtier-benchmark_${MEMTIER_VERSION}.${codename}_${arch}.deb"; \
    url="https://github.com/redis/memtier_benchmark/releases/download/${MEMTIER_VERSION}/${deb}"; \
    curl -fsSL -o "/tmp/${deb}" "$url"; \
    apt-get update; \
    apt-get install -y --no-install-recommends "/tmp/${deb}"; \
    rm -f "/tmp/${deb}"; \
    rm -rf /var/lib/apt/lists/*; \
    memtier_benchmark --version

# Cloud Foundry CLI v8 (compatible with TAS 6.0.x, v3 API)
RUN curl -fsSL https://packages.cloudfoundry.org/debian/cli.cloudfoundry.org.key \
        | gpg --dearmor -o /usr/share/keyrings/cloudfoundry-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/cloudfoundry-archive-keyring.gpg] https://packages.cloudfoundry.org/debian stable main" \
        > /etc/apt/sources.list.d/cloudfoundry-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends cf8-cli \
    && rm -rf /var/lib/apt/lists/* \
    && cf --version

# Ops Manager CLI (om) - latest official release from pivotal-cf/om
ARG OM_VERSION=7.21.2
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    curl -fsSL -o /usr/local/bin/om \
        "https://github.com/pivotal-cf/om/releases/download/${OM_VERSION}/om-linux-${arch}-${OM_VERSION}"; \
    chmod +x /usr/local/bin/om; \
    om --version

# BOSH CLI - for platform-level diagnostics (bosh tasks, bosh ssh, etc.)
ARG BOSH_VERSION=7.10.3
RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    curl -fsSL -o /usr/local/bin/bosh \
        "https://github.com/cloudfoundry/bosh-cli/releases/download/v${BOSH_VERSION}/bosh-cli-${BOSH_VERSION}-linux-${arch}"; \
    chmod +x /usr/local/bin/bosh; \
    bosh --version

# Python virtualenv at /opt/venv keeps us out of the PEP 668 "externally-managed" path
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

WORKDIR /workspace
COPY requirements.txt requirements-dev.txt /workspace/
RUN pip install --no-cache-dir -r /workspace/requirements-dev.txt

COPY . /workspace

EXPOSE 8080
CMD ["bash"]

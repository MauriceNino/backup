# syntax=docker/dockerfile:1

ARG PYTHON_VERSION=3.12

# restic and rclone, pinned and verified against the checksums of the release pages
FROM alpine:3 AS tools

ARG TARGETARCH
ARG RESTIC_VERSION=0.20.0
ARG RESTIC_SHA256_AMD64=0ccd9fa7885074a24603b051e01bf9bd8b5e45d6a1791e9d9887e9e9372107f7
ARG RESTIC_SHA256_ARM64=1188daded239bccb5952a01d2ad33e77a0d3dc34f9d9fc1e7fdda618d44938ef
ARG RCLONE_VERSION=1.76.0
ARG RCLONE_SHA256_AMD64=b00f00b3266c3764413afe599d3ec316f6f43b3e0ea8a0bc1d186d2133e46df7
ARG RCLONE_SHA256_ARM64=ee169016675e23a69d77240565133ff7dbc9b33d16fa8f7053d4af39f1eaeb78

RUN apk add --no-cache curl
RUN <<EOF
set -e
case "$TARGETARCH" in
    amd64) RESTIC_SHA256=$RESTIC_SHA256_AMD64; RCLONE_SHA256=$RCLONE_SHA256_AMD64 ;;
    arm64) RESTIC_SHA256=$RESTIC_SHA256_ARM64; RCLONE_SHA256=$RCLONE_SHA256_ARM64 ;;
    *) echo "Unsupported architecture: $TARGETARCH"; exit 1 ;;
esac

cd /tmp
curl -fsSL --retry 5 --retry-delay 15 --retry-all-errors -o restic.bz2 \
    "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${TARGETARCH}.bz2"
echo "$RESTIC_SHA256  restic.bz2" | sha256sum -c -
bunzip2 restic.bz2
install -m 0755 restic /usr/local/bin/restic

curl -fsSL --retry 5 --retry-delay 15 --retry-all-errors -o rclone.zip \
    "https://downloads.rclone.org/v${RCLONE_VERSION}/rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}.zip"
echo "$RCLONE_SHA256  rclone.zip" | sha256sum -c -
unzip -q -j rclone.zip "rclone-v${RCLONE_VERSION}-linux-${TARGETARCH}/rclone" -d /tmp/rclone
install -m 0755 /tmp/rclone/rclone /usr/local/bin/rclone
EOF

# Builder
FROM ghcr.io/astral-sh/uv:python${PYTHON_VERSION}-alpine AS builder

WORKDIR /build

# The build has no .git to read the version from, so the pipeline passes it in
ARG VERSION=0.0.0
ENV UV_COMPILE_BYTECODE=1 \
    SETUPTOOLS_SCM_PRETEND_VERSION=${VERSION}

COPY pyproject.toml uv.lock README.md ./
COPY src/ src/

RUN uv venv /opt/venv && \
    uv pip install --no-cache --python=/opt/venv .

# Runtime
FROM python:${PYTHON_VERSION}-alpine AS runtime

LABEL org.opencontainers.image.title="backup" \
    org.opencontainers.image.description="Label-driven backup container for Docker hosts, built on restic" \
    org.opencontainers.image.source="https://github.com/MauriceNino/backup" \
    org.opencontainers.image.licenses="GPL-3.0-only"

ENV PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:$PATH" \
    RESTIC_CACHE_DIR=/cache \
    BACKUP_IN_CONTAINER=1

# ca-certificates for HTTPS remotes, openssh-client for SFTP repositories, curl for hooks that run in this container
RUN apk add --no-cache ca-certificates curl openssh-client tzdata

COPY --from=tools /usr/local/bin/restic /usr/local/bin/rclone /usr/local/bin/
COPY --from=builder /opt/venv /opt/venv

# Runs as root: the backup has to read files of any owner. See the docs for running as a fixed UID.
VOLUME ["/state", "/cache"]

# No job is overdue, no last run failed. Needs no Docker access, only the state volume.
HEALTHCHECK --interval=60s --timeout=10s --start-period=30s --retries=1 CMD ["backup", "healthcheck"]

ENTRYPOINT ["/opt/venv/bin/backup"]
CMD ["serve"]

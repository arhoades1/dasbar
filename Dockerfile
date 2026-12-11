# syntax=docker/dockerfile:1

# ---- builder: install the package + deps into an isolated prefix ----
FROM python:3.11-slim AS builder
WORKDIR /build

COPY pyproject.toml LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir --prefix=/install .

# ---- runtime: slim image + host zfs userspace tools ----
FROM python:3.11-slim

# zfsutils-linux provides the `zfs` CLI dasbar shells out to. It talks to the
# host pool via the /dev/zfs bind mount + --pid=host at `docker run` time
# (see docs/architecture.md, "Packaging & host access") rather than anything
# bundled here. It lives in Debian's non-free "contrib" component (ZFS is
# CDDL-licensed), which isn't enabled by default, so turn it on first —
# handling both the deb822 sources format (bookworm+) and the classic
# one-line format.
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i 's/^Components: main$/Components: main contrib/' /etc/apt/sources.list.d/debian.sources; \
    else \
        sed -i 's/ main$/ main contrib/' /etc/apt/sources.list; \
    fi \
    && apt-get update \
    && apt-get install -y --no-install-recommends zfsutils-linux \
    && rm -rf /var/lib/apt/lists/*

# restic is a static binary; take it from the official image rather than Debian's
# older packaged release (the exit codes dasbar relies on need 0.17 or newer).
COPY --from=restic/restic:0.17.3 /usr/bin/restic /usr/local/bin/restic

COPY --from=builder /install /usr/local

ENTRYPOINT ["dasbar"]
CMD ["--help"]

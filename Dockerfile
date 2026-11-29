# Dockerfile for OpenHands Connect in remote (Streamable HTTP) mode.
#
# STATUS: built and exercised locally (Docker 29.9.2, python:3.13-slim). Verified
# as a running container: starts non-root (uid 10001), fails closed with exit 2
# when no credential is configured on a routable bind, serves /healthz
# unauthenticated, 401s an unauthenticated MCP initialize with a resource-metadata
# hint, and completes the OAuth credential path (discovery -> registration ->
# consent -> token -> initialize -> tools/list) in `oauth_enabled` mode. A real
# task lifecycle against a live Agent Server was verified with the bridge run
# directly on the host (bearer and OAuth modes); the *containerised* task run is
# not possible here because Docker Desktop on macOS does not route a container to
# the host's loopback Agent Server and the bridge correctly refuses plaintext
# http to a non-loopback host. NOT built in CI — there is no container build in
# the hosted workflow, so rebuild locally before relying on a specific digest.
#
# Design notes:
# * Two stages, so the runtime image carries no build toolchain.
# * Runs as a non-root user with a fixed uid. A bridge that can start an agent
#   must not also be able to rewrite its own application code.
# * Binds 0.0.0.0 inside the container on purpose: that is how a container
#   accepts traffic from outside it. A non-loopback bind *requires* a bearer
#   token (enforced at startup), so publishing the port without a credential
#   fails loudly instead of exposing an anonymous gateway.
# * No credential is baked in and none is declared as ENV. The bearer token and
#   each environment's session key are read from the process environment at
#   call time, so they appear in neither the image layers nor its history.
# * The configuration file is mounted, not copied: environments and bind
#   settings differ per deployment and must not be frozen into the image.

FROM python:3.13-slim AS build

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build

# Install into a prefix rather than a virtualenv: a venv copied between stages
# needs interpreter-path fixups, a prefix does not.
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --prefix=/install .

FROM python:3.13-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    OH_CONNECT_CONFIG=/etc/openhands-connect/environments.yaml \
    OH_CONNECT_AUDIT_LOG=/var/log/openhands-connect/audit.jsonl \
    OH_CONNECT_HTTP_PORT=8765

RUN groupadd --gid 10001 connect && \
    useradd --uid 10001 --gid connect --shell /usr/sbin/nologin --create-home connect && \
    mkdir -p /etc/openhands-connect /var/log/openhands-connect && \
    chown -R connect:connect /var/log/openhands-connect

COPY --from=build /install /usr/local

USER connect
WORKDIR /home/connect

EXPOSE 8765

# The health route is unauthenticated by design, so a probe needs no credential.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, sys, urllib.request; port = os.environ.get('OH_CONNECT_HTTP_PORT', '8765'); sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:' + port + '/healthz', timeout=3).status == 200 else 1)"

# The port comes from OH_CONNECT_HTTP_PORT, not a --port flag: the healthcheck
# above probes the same variable, so the two cannot disagree. Passing --port
# here would outrank the variable and make an overridden port unreachable.
ENTRYPOINT ["openhands-connect", "--transport", "http"]
CMD ["--host", "0.0.0.0"]

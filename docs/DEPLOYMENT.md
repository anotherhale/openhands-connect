# Deployment guide

This is the operational guide for running OpenHands Connect as a remote MCP
server in front of a private OpenHands Agent Server. It covers the supported
deployment, the network exposure it assumes, the controls that are enforced, and
the parts that are deliberately unverified.

Read [SECURITY.md](SECURITY.md) for the rationale behind each control and the
record of what was exercised on a running container. This document is the
how-to; that one is the why and the evidence.

## Supported shape

```text
  MCP client (IDE / CLI / MCP SDK)
        │  HTTPS + Bearer token
        ▼
  TLS-terminating ingress  (your reverse proxy or a managed tunnel)
        │  HTTP on a private network / loopback
        ▼
  openhands-connect  (container or --transport http)
        │  HTTPS + X-Session-API-Key
        ▼
  Private OpenHands Agent Server   (never publicly exposed)
```

The Agent Server must **not** be reachable from the internet. The bridge is the
only component that talks to it, and it authenticates with the environment's
`X-Session-API-Key`, read from an environment variable at call time. The
credential is never written to disk, logs, or tool output.

A plaintext `http://` `base_url` is accepted **only** for a loopback host. A
non-loopback `base_url` must be `https://`, or the config is refused at load
time — the credential would otherwise cross the wire in clear text. This check
is what stops a container from silently sending the key over plain HTTP to
`host.docker.internal` or a remote address.

## Build

```bash
docker build -t openhands-connect:latest .
```

The image runs as non-root `uid=10001`, uses a read-only-friendly layout, and
carries no credential. `CMD` does not pass `--port`, so `OH_CONNECT_HTTP_PORT`
(which the Dockerfile `ENV` and the healthcheck both reference) is honoured with
`--port` > env > config-file precedence.

## Configure

The server reads one YAML file, pointed at by `OH_CONNECT_CONFIG`
(default `/etc/openhands-connect/environments.yaml`). A minimal remote config:

```yaml
schema_version: 1
environments:
  - id: staging
    name: Staging Agent Server
    provider: openhands
    base_url: https://agent.staging.example.com
    enabled: true
    credential_env_var: OH_STAGING_SESSION_KEY
    default_agent_profile_id: autonomous
    allowed_operations:
      - check_environment
      - create_task
      - get_task
      - get_task_logs
      - get_task_result

server:
  host: 0.0.0.0            # a container must bind its own namespace
  port: 8765
  public_base_url: https://bridge.example.com   # must be https on a real host
  auth_token_env_var: OH_CONNECT_HTTP_TOKEN
  allowed_hosts:
    - bridge.example.com
  rate_limit_per_minute: 120
  max_request_body_bytes: 1048576
```

`examples/environments.example.yaml` has a fuller, annotated version.

### Forwarded headers behind a proxy

Do **not** turn on forwarded-header trust to make TLS-aware behaviour work
unless you also name the proxy. The default is off:

```yaml
server:
  trust_forwarded_proto: false     # default
  trusted_proxy_ips: []            # required if the line above is true
```

When `trust_forwarded_proto: true`, list the proxy's address(es) in
`trusted_proxy_ips`. Enabling the flag with an empty list is refused at load
time, because uvicorn's "trust the direct peer" behaviour lets any client that
can reach the port spoof `X-Forwarded-For` and reset its own rate-limit budget.
The limiter keys on the TCP peer address, not the header.

### Authentication and tokens

The bearer token is read from `auth_token_env_var`. Give it at least
`MIN_BEARER_TOKEN_LENGTH` characters or startup is refused — a guessable secret
fails loudly rather than quietly protecting nothing. A non-loopback bind with no
token configured is refused before the socket opens (exit `2`).

## Run

```bash
docker run -d --name openhands-connect \
  -p 127.0.0.1:8765:8765 \
  -e OH_CONNECT_HTTP_PORT=8765 \
  -e OH_CONNECT_HTTP_TOKEN \
  -e OH_STAGING_SESSION_KEY \
  -v /etc/openhands-connect/environments.yaml:/etc/openhands-connect/environments.yaml:ro \
  -e OH_CONNECT_CONFIG=/etc/openhands-connect/environments.yaml \
  --read-only --tmpfs /tmp \
  openhands-connect:latest
```

`docker-compose.example.yml` is the same deployment in compose form. Publish the
port on loopback (`127.0.0.1`) and put the TLS proxy in front; publishing on
`0.0.0.0` exposes a plaintext endpoint unless the host firewall terminates TLS
in front of it.

`docker run` with `-e OH_CONNECT_HTTP_TOKEN` (no `=value`) takes the token from
your shell environment rather than the command line, so it does not land in
shell history or the process list.

## Network exposure and TLS

- Terminate TLS at the ingress and forward plain HTTP to the bridge on a private
  network or loopback. Set `public_base_url` to the `https://` URL clients use.
- `allowed_hosts` must contain the public host a client sends in its `Host`
  header. A request whose `Host` is neither the configured public host, the bind
  address, nor loopback is rejected (`421`) — this is the DNS-rebinding guard.
- A present `Origin` header that is not a configured origin is rejected (`403`),
  so a browser page on another site cannot drive the server. Non-browser MCP
  clients send no `Origin` and are unaffected.
- The health route `/healthz` answers without a credential, for load balancers.
  It discloses only liveness and the transport/auth *mode*, never an environment
  id, host, or whether a credential is present.

## Tunnel / relay decision

ChatGPT (and other hosted clients) cannot reach loopback, a LAN address, or an
SSH forward, and their connector UI accepts OAuth or no auth — not a static
bearer token. Two topologies are viable, and **both are now exercised up to the
boundary of a real ChatGPT account** (see "Verified ingress" below and
[CHATGPT-INTEGRATION.md](CHATGPT-INTEGRATION.md) for the evidence tables).

1. **OpenAI Secure MCP Tunnel.** OpenAI runs the public endpoint and the tunnel
   client; you supply a `tunnel_id` and a `CONTROL_PLANE_API_KEY`. This keeps
   the Agent Server private and needs no inbound port. Not run here — it needs
   those OpenAI-side credentials.
2. **HTTPS ingress with OAuth (verified here).** Terminate TLS at any ingress
   you control and let the bridge be the OAuth 2.1 authorization server
   (`server.oauth_enabled`, see below). It serves RFC 8414/9728 metadata,
   dynamic registration, PKCE, and a consent gate on an operator pairing code.
   This path was driven end to end over a real TLS-terminating ingress; R19
   additionally proved it **reachable from the public internet** (see the two
   Tailscale modes below and "Verified ingress" for the recipe).

### Verified ingress: TLS-terminating proxy to a loopback bridge

The verified deployment is the least-privilege shape that needs no DNS record,
no paid account, and no inbound port:

- The bridge binds `127.0.0.1:8765` only; the Agent Server stays on loopback and
  is never published.
- A TLS terminator publishes an `https://` origin in front of it with a
  publicly trusted certificate. Equivalent terminators: Tailscale (serve or
  funnel), Caddy, nginx + certbot, or Cloudflare Tunnel. Only the terminator and
  its reachability differ — the bridge config and its security checks are
  identical.
- `public_base_url` is that HTTPS **origin** (no path prefix — see the caveat
  below).

**Tailscale has two modes and they differ in *reachability*, not in TLS:**

| Mode | Command | Reachable from | Certificate |
|---|---|---|---|
| `serve` | `tailscale serve --bg --https=8443 …` | **tailnet only** | Let's Encrypt |
| `funnel` | `tailscale funnel --bg --https=8443 …` | **public internet** | Let's Encrypt |

`serve` is convenient for private testing but an external client (including
ChatGPT) cannot reach it; its hostname does not even resolve in public DNS. Use
`funnel` when the bridge must be reachable from the internet. Funnel only
permits ports **443, 8443, 10000**; `:8443` is a safe default that does not
collide with an existing `:443` site.

Tailscale `funnel` recipe (public; replace the host with your tailnet name):

```bash
# Bridge on loopback only.
OH_CONNECT_CONFIG=/etc/openhands-connect/environments.yaml \
OH_CONNECT_PAIRING_CODE="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')" \
  openhands-connect --transport http            # binds 127.0.0.1:8765

# Publish a PUBLIC HTTPS origin for it, proxying to loopback. Tailscale obtains
# a publicly trusted cert and exposes the funnel port to the internet; the
# bridge itself still binds nothing but 127.0.0.1.
tailscale funnel --bg --https=8443 http://127.0.0.1:8765
# -> https://<host>.<tailnet>.ts.net:8443  is now the PUBLIC base URL

# Verify public reachability from outside your network, e.g. with a public
# HTTP checker or a client pinned to the public ingress IP; do not rely on
# `curl` from the host itself, which may route over the tailnet.
```

For tailnet-only testing, substitute `tailscale serve` and treat the URL as
private. Set `server.public_base_url: https://<host>.<tailnet>.ts.net:8443` in
the config to match. Do **not** put credentials in the URL or in the compose
file; the pairing code comes from the environment.

**Only the funnel port is exposed.** The Agent Server (`:18000`) and the raw
bridge (`:8765`) stay unreachable from the internet; verify with a request to
`http://<public-ip>:18000` and `:8765`, which should be refused.

**Caveat — use an origin-root issuer.** The SDK serves authorization-server
metadata only at `/.well-known/oauth-authorization-server` (no issuer-path
prefix). A strict RFC 8414 client that looks under a path prefix gets `404`, so
give the bridge its own host/port (or an origin-root vhost) rather than
mounting it under a sub-path such as `https://host/connect`.

Full comparison and the exact verified/unverified split are in
[CHATGPT-INTEGRATION.md](CHATGPT-INTEGRATION.md).

### Enabling OAuth mode

```yaml
server:
  host: 127.0.0.1
  port: 8765
  public_base_url: https://bridge.example.com   # required, HTTPS off-loopback
  oauth_enabled: true
  oauth_pairing_code_env_var: OH_CONNECT_PAIRING_CODE
```

```bash
export OH_CONNECT_PAIRING_CODE="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"
openhands-connect --transport http
```

Then add a ChatGPT custom connector at `https://bridge.example.com/mcp` with
authentication **OAuth**. During the consent step ChatGPT's browser flow asks
for the pairing code; paste `OH_CONNECT_PAIRING_CODE`. OAuth mode replaces the
bearer token (they are mutually exclusive); a reverse proxy you control must
terminate TLS and reach the loopback bind. Verify the boundary with
`curl "$BASE/.well-known/oauth-authorization-server"` and
`scripts/e2e_deployed.py --auth oauth` before pointing ChatGPT at it.

## Operational requirements

- **One credential per environment, no failover.** Execution calls must name an
  environment; there is no implicit fallback between local and cloud.
- **Per-client rate limiting is in-process.** It bounds one abusive caller and
  does not survive multiple replicas. For horizontal scale, put a shared limiter
  (or the ingress's own) in front and treat the in-process limiter as a
  backstop.
- **The audit log records actions and environments, not people.** With one
  shared bearer token there is no per-caller identity. A deployment that needs
  attribution must authenticate at a proxy and forward a verified identity; the
  bridge does not invent one.
- **`stop_task` pauses, it does not terminate.** Upstream interrupts a run; the
  task can be resumed. It reports `cancelled=false` for that reason.
- **Pin the base image.** The reference image is not built in CI, so a specific
  digest is not reproducible from the repository; pin what you build.

## Verify a deployment

```bash
# Liveness, no credential needed.
curl -s http://127.0.0.1:8765/healthz

# Must be 401 without a token.
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8765/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' -d '{}'

# A full lifecycle against a deployed endpoint (real task, read-only).
OH_CONNECT_E2E_URL=https://bridge.example.com/mcp \
OH_CONNECT_E2E_TOKEN="$TOKEN" \
OH_CONNECT_E2E_ENVIRONMENT=staging \
uv run python scripts/e2e_deployed.py
```

`scripts/e2e_deployed.py` drives an already-running deployment — not an
in-process app — and writes a JSON evidence file recording every step, the task
id, and the lifecycle states it observed.

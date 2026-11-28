# Connecting ChatGPT to OpenHands Connect

This document records what ChatGPT's Model Context Protocol (MCP) connector
actually requires, what this bridge provides, and the gap between them. It is
written from verified sources rather than expectation, because the gap is the
most important part: **a static bearer token is not one of ChatGPT's supported
connector authentication modes.**

## Short version

| Question | Answer |
| --- | --- |
| Transport ChatGPT speaks | Streamable HTTP |
| Path expected | `/mcp` (configurable here; default matches) |
| Auth modes ChatGPT offers | OAuth, no authentication, or "OAuth or no authentication" |
| Static bearer token supported? | **No** |
| Can ChatGPT reach a private network? | **No** — it calls from OpenAI's infrastructure |
| What bridges that gap | OpenAI Secure MCP Tunnel, or your own public HTTPS ingress |

This bridge implements Streamable HTTP with a bearer token. That is the correct
choice for IDE clients, MCP Inspector, and anything you control. It is *not*
sufficient on its own for ChatGPT, and pretending otherwise would be the
capability-invention this project's charter forbids.

## What ChatGPT requires

From OpenAI's own documentation for custom connectors ("Add custom MCP server" /
"Secure MCP tunnels"):

1. **Transport.** The server must expose Streamable HTTP. ChatGPT does not
   connect over stdio, and does not speak the deprecated HTTP+SSE transport.
2. **Authentication.** A custom connector is configured with one of:
   - **OAuth** — ChatGPT performs an OAuth 2.1 flow; your server must publish
     authorization-server metadata and support dynamic client registration or
     pre-registered clients.
   - **No authentication** — used together with a tunnel or some other
     mechanism that keeps the endpoint private.
   - **"OAuth or no authentication"** — ChatGPT attempts OAuth and falls back.
   There is no field for a static API key or bearer token. A connector that
   requires `Authorization: Bearer <token>` cannot be configured in ChatGPT's
   UI, which is why this bridge's bearer mode does not, by itself, connect.
3. **Reachability.** Requests originate from OpenAI's cloud, not from your
   machine. `localhost`, `127.0.0.1`, an SSH tunnel, a LAN address, or a VPN
   address are all unreachable. An SSH port-forward helps *you* reach the
   service from a browser or CLI; it does nothing for ChatGPT.
4. **TLS.** A publicly reachable endpoint must be HTTPS with a certificate
   ChatGPT trusts.

## The two supported topologies

### Option 1 — OpenAI Secure MCP Tunnel (recommended)

OpenAI's Secure MCP Tunnel inverts the connection: you run a small
`tunnel-client` **inside** your network, it dials out to OpenAI over HTTPS, and
ChatGPT's requests are relayed down that outbound connection. No inbound port,
no public DNS record, no certificate to manage.

Consequences that matter for this project:

- The Agent Server and this bridge stay on loopback. Nothing is published.
- The tunnel is a transport, not an authorization system. Access control is the
  tunnel's own client credentials plus whatever the bridge enforces.
- Per the tunnel protocol documentation, `tunnel-client` can attach extra
  headers to the runtime requests it forwards. That is the hook by which a
  static token could be injected if a deployment needs the bridge's bearer mode
  to stay enabled behind a tunnel — but the bridge's bearer token is then a
  *defence-in-depth* control, not the thing ChatGPT authenticates with.
- It requires a tunnel identity and a control-plane credential (`tunnel_id` and
  a `CONTROL_PLANE_API_KEY`) provisioned from the OpenAI platform. Neither
  exists in this environment, which is the specific reason a live ChatGPT
  connection was not demonstrated here.

Steps, once the credentials exist:

1. Run this bridge in remote mode, bound to loopback:
   `openhands-connect --transport http --host 127.0.0.1 --port 8765`
2. Install and run `tunnel-client` on the same host, pointing it at
   `http://127.0.0.1:8765/mcp`, configured with the tunnel id and control-plane
   key.
3. In ChatGPT, add a custom connector whose URL is the tunnel's published
   endpoint and whose authentication is "No authentication" (the tunnel
   credential is what protects it).
4. Verify with a read-only tool call (`list_environments`) before enabling any
   execution operation.

### Option 2 — Public HTTPS ingress with OAuth

Terminate TLS in front of the bridge and expose an OAuth 2.1 authorization
server on the `/mcp` path. This bridge does not currently do that, but the MCP
Python SDK it is built on ships the building blocks, which makes this a
bounded piece of work rather than a rewrite:

- `mcp.server.auth.routes.create_auth_routes(provider, issuer_url, ...)` builds
  the authorization, token, registration, and revocation routes.
- `mcp.server.auth.provider.OAuthAuthorizationServerProvider` is the protocol
  to implement: `authorize`, `load_authorization_code`,
  `exchange_authorization_code`, `load_refresh_token`, `exchange_refresh_token`,
  `load_access_token`, `get_client`, `register_client`, `revoke_token`.

The work that remains is not mostly protocol plumbing — it is the parts the SDK
deliberately leaves to the integrator:

1. **A token store.** Clients, authorization codes, access tokens, and refresh
   tokens must persist (and rotate) with expiry.
2. **A consent decision.** `authorize` is where a human is asked to approve the
   client. This bridge has no user identity or session concept, so a naive
   implementation auto-approves — which is equivalent to no authentication
   while looking like OAuth. That is a security decision, not a shortcut, and it
   needs an explicit gate (a pre-registered client list, or an operator-issued
   pairing code) before it is exposed.
3. **Reachability.** Still required: a public HTTPS endpoint. OAuth does not
   solve it, and it is the harder of the two problems in this environment.

## What this bridge provides (verified)

Implemented and covered by tests in `src/openhands_connect/remote.py` and
`src/openhands_connect/tests/test_remote_transport.py`, and — for the first six
bullets below — re-checked against a **running container** rather than only
in-process (see `docs/SECURITY.md` for the evidence table):

- Streamable HTTP transport on a configurable path, `/mcp` by default.
- Bearer-token authentication with a constant-time comparison, and a minimum
  token length so a trivially guessable secret is refused at startup.
- **Fail-closed startup**: a non-loopback bind with no configured credential is
  refused before the socket opens, with an actionable message. Verified against
  the installed binary and inside the container (`exit 2`).
- DNS-rebinding protection: a request whose `Host` header is not the configured
  public host, the bind address, or loopback is rejected. Verified: an unknown
  `Host` yields `421`.
- An unauthenticated `/healthz` that reports liveness and transport/auth mode
  only — no environment ids, no versions, no credential state.
- Per-client rate limiting. Verified live: a 120/min budget admits 120 and then
  returns `429`.
- A refusal to accept a plaintext `http` public base URL for a non-loopback
  host, because the bearer token would cross the wire in clear text.

## What was verified end to end (and how to repeat it)

`scripts/e2e_deployed.py` drives a **deployed** endpoint over Streamable HTTP —
not an in-process app — and runs the whole mission workflow:

```bash
OH_CONNECT_E2E_URL=https://bridge.example.com/mcp \
OH_CONNECT_E2E_TOKEN=... \
OH_CONNECT_E2E_ENVIRONMENT=staging \
uv run python scripts/e2e_deployed.py
```

It verifies: MCP `initialize`, tool discovery, `list_environments`,
`check_environment` (including that the credential is *accepted*, not merely
that the server answered), `create_task`, polling to a terminal state, log
retrieval, and result retrieval — failing loudly if any step does not hold.

Run against the container on this machine, it completed with real evidence
rather than a transcript echo: `running -> completed`, 22 log entries, and an
agent report naming the actual branch (`feat/remote-mcp-transport-and-deployment`)
and commit (`73d1618`, "Close a forwarded-header rate-limit bypass in the HTTP
transport") of the repository it was pointed against — plus an accurate note
that the working tree had one modified file (`scripts/e2e_deployed.py`). Those
values were only knowable by running commands in the real workspace, so the
result proves the round trip carried a real task rather than echoing a canned
reply. Each run writes a JSON evidence file (steps, task id, lifecycle states,
timings) under `--evidence-dir` (or `OH_CONNECT_E2E_EVIDENCE_DIR`,
default `.e2e-evidence`).

The report text is agent output, so it is evidence that the task ran and that
its answer came back through the bridge — not evidence that every sentence the
agent wrote is correct. Verify claims about the repository against the
repository.

## What is deliberately not claimed

- **A live ChatGPT connection.** It needs tunnel credentials that are not
  available in this environment. Everything up to the tunnel boundary is
  verified; the tunnel hop is not.
- **OAuth.** No authorization server is wired up here. The SDK provides the
  route builders and the provider protocol, so it is a bounded addition, but
  nothing about an OAuth flow has been exercised. Bearer is what is implemented
  and tested; the two are not interchangeable from ChatGPT's point of view.
- **That bearer mode is useless.** It is the right control for IDE and CLI
  clients, and it remains meaningful behind a tunnel as a second layer. It is
  simply not what ChatGPT's connector UI can be configured with.
- **Any tunnel product.** No Secure MCP Tunnel, ingress, or reverse proxy was
  run. What the container validates is the bridge side of the boundary, with
  the client reaching the container's published port directly.
- **A cloud-hosted Agent Server.** The full task lifecycle was run with the
  bridge on the same host as a local Agent Server on `127.0.0.1:18000` (same
  network namespace, no relay). The container was validated separately for
  MCP handshake, tool discovery, a `401` boundary, and environment listing, but
  a *containerised* task run against the Agent Server was not possible here:
  Docker Desktop on macOS does not route a container to the host's loopback
  (`--network host` and `host.docker.internal` both fail), and the bridge
  correctly refuses plaintext `http` to a non-loopback host — the very check
  that prevents sending the credential in clear text. A real remote deployment
  names an `https://` Agent Server and needs no such workaround.

## Tools exposed to a connector

Whatever the configured environments allow, per environment:

`list_environments`, `check_environment`, `create_task`, `get_task`,
`get_task_logs`, `get_task_result`, `send_task_message`, `stop_task`.

Grant execution operations (`create_task`, `send_task_message`, `stop_task`)
only on the environments where an autonomous agent is actually intended to act.
A read-only connector is a supported and sensible configuration; see the
`staging` environment in `examples/environments.example.yaml`.

`stop_task` is worth understanding before wiring it to a chat client: upstream
*interrupts* a run rather than terminating it. The task pauses and can be
resumed by sending a new message. It reports `cancelled=false` for that reason.

## Verifying a deployment without ChatGPT

Before pointing any client at a new deployment, confirm the boundary holds:

```bash
# Liveness, no credential needed.
curl -s http://127.0.0.1:8765/healthz

# Must be 401 without a token.
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8765/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{}'

# A real MCP session, with the token.
# (see src/openhands_connect/tests/test_remote_e2e.py for a full lifecycle)
```

The end-to-end test in `test_remote_e2e.py` is the reference: it starts this
app on a real socket, connects with the MCP SDK client, runs a task on a live
Agent Server, and asserts that the agent's side effect (a file it was told to
create) actually exists. A status of "completed" with no file fails the test.

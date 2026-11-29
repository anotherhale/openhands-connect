# Connecting ChatGPT to OpenHands Connect

This document records what ChatGPT's Model Context Protocol (MCP) connector
actually requires, what this bridge provides, and the remaining gap between
them. It is written from verified sources rather than expectation. The
authentication gap is now closed — the bridge is its own OAuth 2.1
authorization server — and the path has been driven end to end over a real
TLS-terminating ingress, first over a tailnet-restricted HTTPS origin (R18) and
then over a **public-internet** HTTPS origin (R19). The only hop not exercised
is ChatGPT's own servers dialling such an endpoint, which needs a ChatGPT
account this environment does not have; see "Verified through public HTTPS" and
"Public-internet verification (R19)" for exactly what was proven, and "What is
deliberately not claimed" for the remainder.

## Short version

| Question | Answer |
| --- | --- |
| Transport ChatGPT speaks | Streamable HTTP |
| Path expected | `/mcp` (configurable here; default matches) |
| Auth modes ChatGPT offers | OAuth, no authentication, or "OAuth or no authentication" |
| Static bearer token supported? | **No** — but the bridge can *be* the OAuth server |
| Can ChatGPT reach a private network? | **No** — it calls from OpenAI's infrastructure |
| What bridges that gap | OpenAI Secure MCP Tunnel, or your own public HTTPS ingress |

This bridge implements Streamable HTTP with two mutually exclusive credential
modes:

- **Bearer** (`server.auth_token_env_var`) — a shared token, ideal for IDE
  clients, MCP Inspector, and anything you control. ChatGPT's connector UI has
  no field for it, so bearer alone cannot connect ChatGPT.
- **OAuth** (`server.oauth_enabled`) — the bridge is its own OAuth 2.1
  authorization server. **This is the mode ChatGPT uses.** It is implemented,
  unit-tested, and verified live end to end over HTTPS, including over a
  **public-internet** origin; see "Verified through public HTTPS" and
  "Public-internet verification (R19)" for the topology integral to the evidence.

Either way, ChatGPT reaches the bridge over the public internet, so you still
need a reachable HTTPS endpoint or an OpenAI Secure MCP Tunnel. OAuth solves the
*authentication* half; reachability is separate.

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

### Option 2 — OAuth over public HTTPS (implemented)

The bridge is a self-contained OAuth 2.1 authorization server. ChatGPT registers
itself dynamically, runs an authorization-code + PKCE grant, and calls `/mcp`
with the access token it receives. No pre-shared secret is needed.

**Enable it** in the `server:` block of your config (see
`examples/environments.example.yaml`):

```yaml
server:
  host: 127.0.0.1
  port: 8765
  mcp_path: /mcp
  public_base_url: https://bridge.example.com   # required; must be HTTPS off-loopback
  oauth_enabled: true
  oauth_pairing_code_env_var: OH_CONNECT_PAIRING_CODE   # required in OAuth mode
  rate_limit_per_minute: 120
```

Then export the pairing code — a short secret *you* hold, never sent to ChatGPT
— and start the bridge:

```bash
export OH_CONNECT_PAIRING_CODE="$(python -c 'import secrets;print(secrets.token_urlsafe(24))')"
openhands-connect --transport http
```

`oauth_enabled` refuses to start unless `public_base_url` is set and
`oauth_pairing_code_env_var` names a variable that holds a non-empty code. Bearer
and OAuth are mutually exclusive: if `oauth_enabled` is true the bearer
`auth_token_env_var` is not used.

**What the bridge serves in OAuth mode:**

| Endpoint | Purpose |
| --- | --- |
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata (issuer, endpoints, `S256`) |
| `GET /.well-known/oauth-protected-resource/mcp` | RFC 9728 metadata (resource, authorization server) |
| `POST /register` | Dynamic client registration; public (`none`) clients accepted |
| `GET /authorize` | Serves the operator consent form; **never** auto-approves |
| `POST /__connect/consent` | Validates the pairing code, then resumes `/authorize` |
| `POST /token` | Authorization-code and rotating refresh-token grants |
| `POST /revoke` | Token revocation |

**Connect from ChatGPT:**

1. Deploy behind HTTPS (a reverse proxy in front of the loopback bind, or a
   tunnel — see Option 1). `public_base_url` must equal the URL ChatGPT dials.
2. In ChatGPT, add a custom connector with the URL
   `https://bridge.example.com/mcp` and authentication **OAuth**.
3. ChatGPT fetches the metadata, registers a client, and opens the consent page.
4. When the consent page asks for a pairing code, paste the value of
   `OH_CONNECT_PAIRING_CODE`. Approval is single-use and short-lived.
5. ChatGPT exchanges the code for a token and calls the read-only tools first
   (`list_environments`, `check_environment`). Grant execution operations only
   on environments where an agent should actually act.

The consent step is the security boundary. Approval is decided inside the
provider (`ConsentOAuthProvider.authorize`), not only in the form handler, so an
attacker who reaches `/authorize` directly gets an error, not a token. An access
token is bound to one resource (`public_base_url` + `mcp_path`) and refresh
tokens rotate on every use; replaying a used code or refresh token fails.

Reachability is still required: OAuth does not make a loopback bind reachable
from OpenAI's cloud. Provide an HTTPS ingress or a tunnel.

## What this bridge provides (verified)

Implemented and covered by tests in `src/openhands_connect/remote.py`,
`src/openhands_connect/oauth.py`, `src/openhands_connect/tests/test_remote_transport.py`
and `src/openhands_connect/tests/test_oauth_authorization_server.py`, and — for
the transport bullets — re-checked against a **running server on a real socket**
rather than only in-process (see `docs/SECURITY.md` for the evidence table):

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
  host, because the credential would cross the wire in clear text.
- **OAuth 2.1 authorization-server mode** (`oauth_enabled`): RFC 8414 and RFC 9728
  discovery, dynamic registration for public clients, PKCE S256, rotating refresh
  tokens, revocation, and a consent gate decided inside the provider on an
  operator pairing code. The 401 from `/mcp` carries a `resource_metadata=` hint.
  Verified live: the full discovery → registration → consent → token flow, then a
  real task through the resulting access token (task `3f60404c`,
  `running -> completed`).

## What was verified end to end (and how to repeat it)

`scripts/e2e_deployed.py` drives a **deployed** endpoint over Streamable HTTP —
not an in-process app — and runs the whole mission workflow. It supports both
credential modes.

Bearer mode:

```bash
uv run python scripts/e2e_deployed.py \
  --url https://bridge.example.com/mcp \
  --token "$OH_CONNECT_E2E_TOKEN" \
  --environment staging
```

OAuth mode — the exact flow a ChatGPT connector performs:

```bash
uv run python scripts/e2e_deployed.py \
  --auth oauth \
  --url https://bridge.example.com/mcp \
  --pairing-code "$OH_CONNECT_PAIRING_CODE" \
  --environment staging
```

In OAuth mode the script does not shortcut to a shared token. It fetches the
protected-resource metadata, follows it to the authorization server, registers a
public client, drives the consent form with the pairing code, exchanges the
authorization code (with a real PKCE verifier), and uses the resulting access
token for every MCP call. A pass therefore exercises every hop ChatGPT depends
on up to (but not including) OpenAI's own network.

Both modes then verify: MCP `initialize`, tool discovery, `list_environments`,
`check_environment` (including that the credential is *accepted*, not merely
that the server answered), `create_task`, polling to a terminal state, log
retrieval, and result retrieval — failing loudly if any step does not hold.

Run against a local deployment on this machine (bridge on `127.0.0.1:8790`,
a live Agent Server on `127.0.0.1:18000`), both modes completed with real
evidence:

- **OAuth**: `https://chatgpt.com`-style flow, `token_type=Bearer`,
  `expires_in=3600`, refresh token issued; task `3f60404c` went
  `running -> completed`, 25 log entries.
- **Bearer**: task `001e842b` went `running -> completed`, 24 log entries.

In both cases the agent's report named the actual branch (`main`), commit
(`0382c75`), and the real working-tree state of the repository it was pointed
against, so the round trip carried a real task rather than echoing a canned
reply. Each run writes a JSON evidence file (steps, task id, lifecycle states,
timings, and — in OAuth mode — the issuer, resource, and client id) under
`--evidence-dir` (or `OH_CONNECT_E2E_EVIDENCE_DIR`, default `.e2e-evidence`).

The report text is agent output, so it is evidence that the task ran and that
its answer came back through the bridge — not evidence that every sentence the
agent wrote is correct. Verify claims about the repository against the
repository.

## What is deliberately not claimed

- **A live connection from ChatGPT's own infrastructure.** It needs a ChatGPT
  workspace where a custom connector can be added, and that account step is not
  available in this validation environment. The OAuth flow that ChatGPT performs
  *is* verified against a **public-internet HTTPS endpoint** (see "Verified
  through public HTTPS" and "Public-internet verification (R19)" below) using an
  automated client that follows the identical discovery, registration, consent,
  and token steps. The one hop not exercised is ChatGPT's own servers dialling the
  endpoint and invoking a tool — everything on this side of that hop is proven.
- **That bearer mode is useless.** It remains the right control for IDE and CLI
  clients, and a meaningful second layer behind a tunnel. It is simply not what
  ChatGPT's connector UI can be configured with.
- **A cloud-hosted Agent Server.** The full task lifecycle was run with the
  bridge on the same host as a local Agent Server on `127.0.0.1:18000` (same
  network namespace, no relay), in both bearer and OAuth modes. A *containerised*
  bridge calling the host's Agent Server was not validated here: Docker Desktop
  on macOS does not route a container to the host's loopback, and the bridge
  correctly refuses plaintext `http` to a non-loopback host. A real remote
  deployment names an `https://` Agent Server and needs no such workaround.

## Verified through public HTTPS

> **R19 correction — read this first.** R18 described the deployment below as a
> "public HTTPS endpoint". It was **not** publicly reachable: `tailscale serve`
> publishes an HTTPS origin **within the tailnet only**. The TLS certificate was
> publicly trusted and the transport was HTTPS, but an arbitrary internet client
> could not connect, and the hostname did not resolve in public DNS. The OAuth +
> MCP + Agent Server evidence below is real and still stands — it was simply
> gathered over a *tailnet-restricted* HTTPS origin, not the public internet.
>
> R19 re-ran the same path over **Tailscale Funnel**, which *is* public, and
> proved reachability from outside the tailnet (three third-party nodes in
> Indonesia, India and Iran each got HTTP 200 over trusted TLS). See
> "Public-internet verification (R19)" below for that evidence and for the
> precise distinction between TLS trust, HTTPS transport, tailnet access, and
> public-internet access.

A deployment was stood up and exercised end to end over an HTTPS endpoint with
a **publicly trusted** Let's Encrypt certificate. A real TLS-terminating ingress
fronts the real bridge, driving the real OAuth + MCP + Agent Server path.

**Topology** (least-privilege, no new paid infrastructure, no DNS change):

- The bridge runs on the host, bound to `127.0.0.1:8765` only.
- A **Tailscale** listener terminates TLS with a publicly trusted Let's Encrypt
  certificate for the host `https://<host>.ts.net:8443` and proxies to
  `127.0.0.1:8765`. The Agent Server stays on loopback and is never exposed.
- `public_base_url` is set to the HTTPS origin. Because the issuer is an origin
  root (no path prefix), RFC 8414 discovery at
  `/.well-known/oauth-authorization-server` resolves correctly — see the
  sub-path caveat under "Deployment constraints" below.

Which Tailscale mode you pick decides **who can reach it**:

| Mode | Command | Reachable from | Use when |
|---|---|---|---|
| `serve` | `tailscale serve --bg --https=8443 …` | your **tailnet only** | private testing; R18 used this |
| `funnel` | `tailscale funnel --bg --https=8443 …` | the **public internet** | ChatGPT and any external client; R19 verified this |

This is *the same code* a Cloudflare Tunnel, Caddy, nginx+TLS, or OpenAI's
Secure MCP Tunnel would front; only the TLS terminator and its reachability
differ.

**What was verified over the HTTPS endpoint** (R18, tailnet-restricted; R19
repeated every row over public Funnel with the same results):

| Step | Result |
|---|---|
| TLS chain validates; `https://` served by Let's Encrypt cert | pass |
| Plain `http://` to the HTTPS port is refused (400, no app served) | pass |
| AS metadata `issuer`/endpoints use the public HTTPS URL (no localhost) | pass |
| Protected-resource metadata `resource` = `https://…/mcp` | pass |
| Dynamic client registration (public client, `none`) | 201 |
| Authorize → consent form → 302 with code; `state` round-trips byte-for-byte (incl. `#`) | pass |
| Token exchange (PKCE S256) | 200 |
| MCP `initialize` + `tools/list` (8 tools) | pass |
| `check_environment` → reachable / credential accepted | pass |
| `create_task` → monitor → `completed` | task id recorded |
| `get_task_result` returns the agent's read-only report | pass |
| Refresh-token rotation; new access token re-initialises and lists tools | pass |

The read-only verification task pointed at a clone of this repository and
correctly reported branch, short SHA, and a clean working tree — real agent
output, not an echo.

**Security negatives, repeated against the HTTPS endpoint** (R18 tailnet; R19
repeated every row over public Funnel with the same results):

| Probe | Expected | Observed |
|---|---|---|
| No token | 401 | 401 |
| Invalid token | 401 | 401 |
| Token minted for a different `resource`/audience | 401 | 401 |
| Invalid `Origin` | 401 | 401 |
| Spoofed `X-Forwarded-For` / `X-Forwarded-Host` | 401 | 401 |
| Forged consent transaction id | 400 | 400 |
| Incorrect pairing code → repeated | lockout 429 | 400×5 then 429 |
| Unregistered client at `/authorize` | 400 | 400 |
| Oversized consent body | 413 | 413 |
| Authorization-code reuse | second refused | 200 then 400 |
| Wrong PKCE verifier | 400 | 400 |
| Error body leaks secrets/internal host/ports | no | none found |

**Metadata fix shipped with this verification.** The MCP SDK's
`/.well-known/oauth-authorization-server` hardcodes
`token_endpoint_auth_methods_supported` to the two secret-based methods even
though its token handler accepts public clients (`none`) — the method ChatGPT
registers with. A strict client that reads discovery before registering would
refuse. The bridge now serves metadata that also advertises `none`, with a
regression test that fails without the fix. See ADR 0004.

### Public-internet verification (R19)

R19 asked a sharper question than R18 did: not "is the certificate trusted?" but
"can a client **outside the tailnet** reach it?" Four properties are distinct and
must not be conflated:

| Property | R18 (`tailscale serve`) | R19 (`tailscale funnel`) |
|---|---|---|
| Trusted TLS certificate | yes (Let's Encrypt) | yes (Let's Encrypt) |
| HTTPS transport | yes | yes |
| Reachable from the tailnet | yes | yes |
| **Reachable from the public internet** | **no** | **yes** |
| Reachable by ChatGPT's servers | not tested | not tested (needs an account) |

**How R19 proved public reachability** (all from the same host, with the bridge
still bound to `127.0.0.1:8765` and the Agent Server still on loopback):

1. **Public DNS.** With Funnel on, `little-mac.tail8f4150.ts.net` resolves on
   public resolvers (`1.1.1.1`) to Tailscale's public ingress IPs
   `208.111.34.11` / `208.111.35.209`. With Serve only, it did not resolve
   publicly at all.
2. **Routing.** `route -n get 208.111.34.11` goes via the physical WAN gateway
   (`192.168.1.1`, interface `en1`); the tailnet address `100.86.241.18` goes via
   `utun5`. So traffic to the ingress IP leaves over the internet, not the tunnel.
3. **Third-party vantage points.** `check-host.net` nodes in **Indonesia, India
   and Iran** each fetched `https://…:8443/healthz` and received **HTTP 200** from
   `208.111.34.11` / `208.111.35.209`. This is the decisive, off-host evidence:
   clients on unrelated networks reached the bridge.
4. **Trusted TLS from the public IP.** `openssl s_client -connect 208.111.34.11:8443
   -servername …` returns `Verify return code: 0 (ok)`, `CN=little-mac.tail8f4150.ts.net`,
   issuer `Let's Encrypt`, SAN matching the host.
5. **Full workflow over the public path.** A client pinned (via forced DNS) to
   `208.111.34.11` completed the entire path — 22/22 checks: discovery metadata,
   PRM, dynamic registration, authorize → consent → code, PKCE token exchange,
   MCP `initialize` + `tools/list` (8 tools), `check_environment`, `create_task` →
   `completed` (task `6bcc7d86-fdba-4aff-b65f-795626b19c59`), `get_task_result`
   (real read-only report of branch/SHA/clean tree), refresh rotation, and
   re-initialisation with the refreshed token.
6. **Security negatives over the public path.** 13/13 held: no token `401`,
   bad token `401`, bad `Origin` `401`, spoofed `X-Forwarded-*` `401`, forged
   consent `400`, unregistered client `400`, oversize body `413`, code reuse
   `400`, wrong PKCE `400`, wrong-audience token `401`, pairing lockout `429`,
   refresh rotation (old token `400`), error bodies redacted (no internal
   host/port/secret).
7. **Blast radius.** The Agent Server (`:18000`) and the raw bridge (`:8765`)
   were **not** reachable on the public IPs (`connection refused`); only the
   `:8443` HTTPS origin is funneled. The host's existing `:443` app stayed
   `tailnet only`.

**What R19 did *not* prove.** ChatGPT's own infrastructure completing the
handshake and invoking a tool. That requires configuring a connector in a
ChatGPT account and observing it call the bridge; it was not available in this
environment. Everything on the bridge side of that hop is proven over the public
internet; the ChatGPT-originated call is not.


### Deployment constraints and caveats (honest limits)

- **Origin-root issuer is the supported shape.** With a path-prefixed issuer
  (e.g. `https://host/connect`), the SDK still serves AS metadata only at the
  bare `/.well-known/oauth-authorization-server`, so a strict RFC 8414 client
  that looks under the path prefix gets 404. Give the bridge its own
  origin-root host/port (as the verified deployment does) rather than a
  sub-path mount.
- **OAuth state is in-memory.** Configuration, registered clients, consent
  transactions, grants and refresh tokens live in the process. A restart drops
  them: existing ChatGPT connections must re-authorize (a fresh consent
  approval) after the bridge restarts. Plan restarts accordingly; there is no
  durable grant store yet.
- **The tailnet `serve` listener is a convenience ingress, not a security
  boundary.** The bridge's own Host/Origin/token/PKCE checks are what protect
  it; a different TLS terminator is fine. Do not weaken those to "make the
  tunnel work."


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

Before pointing any client at a new deployment, confirm the boundary holds.

Bearer mode:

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

OAuth mode — the discovery documents a connector reads, then the 401 that must
carry the resource-metadata hint:

```bash
BASE=http://127.0.0.1:8765
curl -s "$BASE/.well-known/oauth-authorization-server" | python -m json.tool
curl -s "$BASE/.well-known/oauth-protected-resource/mcp" | python -m json.tool

# Must be 401 and must include resource_metadata= in WWW-Authenticate.
curl -s -D - -o /dev/null -X POST "$BASE/mcp" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{}' | grep -i 'www-authenticate'

# Must show the consent form, never redirect with a code.
curl -s "$BASE/authorize?response_type=code&client_id=x&redirect_uri=https://example.com/cb" \
  | grep -i 'pairing code'
```

Then `scripts/e2e_deployed.py` (above) drives the full flow plus a real task.

The end-to-end test in `test_remote_e2e.py` is the in-repo reference: it starts
this app on a real socket, connects with the MCP SDK client, runs a task on a
live Agent Server, and asserts that the agent's side effect (a file it was told
to create) actually exists. A status of "completed" with no file fails the test.
`test_oauth_authorization_server.py` covers the OAuth surface in-process without
a network or an Agent Server.

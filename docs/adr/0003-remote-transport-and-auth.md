# ADR 0003: Remote Transport and Its Authentication Model

- **Status:** Accepted
- **Date:** 2026-11-27
- **Supersedes:** nothing. Extends ADR 0001, which left relay, approval, and
  authentication as "a separate design concern".

## Context

ADR 0001 chose MCP as the client interface and deferred connectivity. The MVP
shipped a stdio bridge, which only a process that spawns it can use. Connecting
a cloud client (ChatGPT), an IDE, or a remote operator requires the bridge to
listen on the network. That is a materially different security posture: a
reachable gateway can start autonomous agents on configured environments.

Two client populations pull in different directions:

- **Clients we control or that run locally** (MCP Inspector, IDE extensions,
  CLI tooling) can present a static credential. A bearer token is sufficient,
  well understood, and easy to rotate.
- **ChatGPT's custom connectors** accept OAuth, no authentication, or "OAuth or
  no authentication". There is no field for a static API key. A bearer-only
  endpoint cannot be configured in ChatGPT at all.

The second point is not a preference; it is a constraint that decides the scope
of what this ADR can honestly deliver.

## Decision

### 1. Serve Streamable HTTP, not HTTP+SSE

The MCP `streamable_http_app()` transport is what current clients use, and
deprecated HTTP+SSE would be extra surface with no adopter. The path defaults to
`/mcp` because that is what connectors expect.

### 2. Authenticate with a bearer token, verified by a static token verifier

`StaticTokenVerifier` compares in constant time and requires a minimum token
length. This is the smallest control that makes a public-ish endpoint
defensible for the clients that can present a token.

Rejected alternatives:

- **No authentication.** A public endpoint that starts agents with no
  credential is not a configuration this project will ship.
- **A shared secret in a URL path or query string.** It leaks into logs,
  proxies, and browser history, and cannot be rotated without changing every
  client's URL.
- **OAuth as the only mode.** It would break every client that can present a
  token today, in exchange for an authorization server this bridge does not
  have. OAuth should be an *additional* mode, not the replacement.

### 3. Fail closed on a routable bind with no credential

Refusing to start is deliberate. A warning on stderr is easy to miss, and the
failure mode — an anonymous agent-launching endpoint — is severe and silent.
Declaring `server.auth_token_env_var` at all also enforces auth on loopback, so
a configured deployment cannot accidentally run without it.

The container image binds `0.0.0.0` by necessity; this rule is what makes that
safe. It is enforced at app-build time as well as startup, so no code path can
skip it.

### 4. The health route is unauthenticated but discloses nothing

Orchestrators cannot hold credentials. `/healthz` reports liveness and the
transport/auth *mode* only. It must not reveal environment ids, versions, or
whether a credential is configured: unauthenticated metadata is still metadata.

### 5. Do not implement OAuth in *this* change

The MCP SDK ships `create_auth_routes` and the
`OAuthAuthorizationServerProvider` protocol, so OAuth is bounded work rather
than a rewrite. It is still out of scope for ADR 0003 because the hard part is
not the protocol: it is a consent decision. `authorize` is where a human approves
a client, and this bridge has no user identity model. An auto-approving
`authorize` is indistinguishable from no authentication while looking more
reassuring — exactly the kind of capability theatre ADR 0001 and the charter
forbid.

OAuth was therefore recorded as a defined follow-up with its prerequisites
written down, not as a half-built feature. **That follow-up is now delivered; see
[ADR 0004](0004-oauth-authorization-server.md)**, which implements OAuth mode
with a pairing-code consent gate that lives in the provider, not only in the
form handler.

## Consequences

### Positive

- Any client that can hold a token — IDE, CLI, Inspector — can use the bridge
  over the network today, with a real authentication boundary.
- Misconfiguration cannot silently expose an agent-launching endpoint.
- The path to ChatGPT is documented and bounded: a tunnel (no code) or OAuth
  (bounded code with identified prerequisites).
- The core and domain layers are untouched. `remote.py` is the only new module,
  so the stdio path and the upstream adapter are unaffected.

### Tradeoffs

- **ChatGPT is not connected by this change.** Its auth model does not accept a
  static token, and the tunnel credentials this environment lacks are the
  missing piece. Stated plainly rather than papered over.
- A bearer token is a shared secret with no per-user identity, so the audit log
  cannot attribute a call to a person. It records the action and environment,
  not an actor. Acceptable while the clients are operators and tools; not
  acceptable for multi-user access, which is what OAuth would fix.
- Rate limiting is per-client in-process. It bounds one abusive caller and does
  not survive multiple replicas; a shared limiter is a deployment concern.
- Trust in forwarded headers is opt-in and names its proxies. The original
  implementation defaulted `trust_forwarded_proto` to true and pinned
  `forwarded_allow_ips` to loopback, which made the rate limiter spoofable by
  any client reaching the port. It now defaults off, and enabling it requires a
  non-empty `trusted_proxy_ips`; `run_http` passes `""` (trust no peer) rather
  than uvicorn's `None` default (trust the direct peer) when trust is off.
- TLS termination is the operator's responsibility. A plaintext public URL is
  refused, but the bridge cannot verify the certificate chain a client used.

## Verification

- `src/openhands_connect/tests/test_remote_transport.py` — covers auth
  enforcement, fail-closed startup, DNS-rebinding rejection, a hostile `Origin`
  (`403`) with same-origin/absent accepted, health disclosure, rate limiting,
  forwarded-header trust (off by default; enabling without named proxies is
  refused; the production uvicorn config is asserted not to trust the direct
  peer; a real-socket test proves a spoofed `X-Forwarded-For` cannot evade the
  limiter), and config validation. Each security control was mutation-checked:
  the control was reverted and the corresponding test confirmed to fail.
- `src/openhands_connect/tests/test_remote_e2e.py` — opt-in live test that
  starts the app on a real socket, connects with the MCP SDK client, runs a task
  on a live Agent Server, and asserts the agent's file side effect exists.
- `scripts/e2e_deployed.py` — drives an already-deployed endpoint (the running
  container, in practice) through the full lifecycle: init, tool discovery,
  environment listing and health, task creation, polling to a terminal state,
  log retrieval, and result retrieval. This is the client used to validate the
  deployment as a deployment rather than as an app instance.
- Fail-closed startup was verified against the installed binary and entrypoint,
  and again inside the container (`exit 2`), not only in unit tests.
- On the running container: `401` for a missing and for a wrong token, `421` for
  a foreign `Host`, `413` for a 2 MB body, `429` after a 120/min budget,
  `exit 0` on `SIGTERM`, and an audit log free of both credentials.

### Two defects the deployment run found

Both were invisible to the unit gate and to review, and both are now fixed with a
test that was mutation-checked:

- **`OH_CONNECT_HTTP_PORT` was dead configuration.** The Dockerfile set it and
  the healthcheck read it, but the application never did. Rebinding the
  container to another port bound the new port and left the healthcheck probing
  the default one, so a healthy container reported `unhealthy`. The port now
  resolves `--port` > `OH_CONNECT_HTTP_PORT` > config file, and the image no
  longer pins `--port` in `CMD` — a flag would shadow the variable and restore
  the split.
- **`create_task` audit rows had no task id.** `_run` only accepted a task id
  known *before* the call, which a creation call cannot supply, so every
  successful `create_task` was logged with `task_id: null` and the trail could
  not tie a bridge call to the conversation it started. `_run` now takes an
  optional `task_id_of` projection and fills the id in from the result.

A third gap was examined and left as a documented limitation rather than
"fixed": `principal` is always `"local"`. With one shared bearer token there is
no per-caller identity, and inventing one would put a fabricated identity in an
audit log — worse than an honest `"local"`.

## Follow-ups

1. ~~OAuth authorization server mode, gated on a consent design (pre-registered
   clients or an operator pairing code) so `authorize` cannot auto-approve.~~
   **Delivered in [ADR 0004](0004-oauth-authorization-server.md).**
2. OpenAI Secure MCP Tunnel instructions, once tunnel credentials exist to
   verify them.
3. Shared rate limiting for multi-replica deployments.
4. A shared OAuth token store for multi-replica deployments (ADR 0004 ships an
   in-memory one).

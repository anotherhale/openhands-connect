# ADR 0004: OAuth 2.1 Authorization-Server Mode

- **Status:** Accepted
- **Date:** 2026-11-28
- **Supersedes:** ADR 0003 §5 ("Do not implement OAuth in this change") and
  ADR 0003 follow-up 1. The rest of ADR 0003 stands.

## Context

ADR 0003 delivered a bearer-authenticated Streamable HTTP transport and recorded
OAuth as a bounded follow-up, deliberately not built, because the hard part is a
*consent decision*: this bridge has no user identity model, so a naive
`authorize` auto-approves — authentication theatre that looks like a control
while enforcing nothing.

The remaining mission was to make the bridge usable from ChatGPT. ChatGPT's
custom connectors accept OAuth, no authentication, or "OAuth or no
authentication" — never a static bearer token. Bearer-only therefore cannot
connect ChatGPT at all. OAuth is not an optional nicety here; it is the only
supported credential path.

## Decision

Implement OAuth 2.1 authorization-server mode as an **additional, mutually
exclusive** mode (`server.oauth_enabled`), leaving bearer intact.

### 1. Consent is a real decision, enforced in the provider

`ConsentOAuthProvider.authorize` refuses any request that does not carry a
single-use approval token. The operator mints that token by presenting a
**pairing code** (`oauth_pairing_code_env_var`) to the consent form, out of
band from the client. The pairing code never travels to ChatGPT; only the
approval token does, and only once, with a short TTL.

Crucially, the check lives in `authorize`, not only in the HTTP form handler.
Removing the consent middleware cannot silently turn the bridge into an
auto-approving server; a provider-level test drives `authorize` with no approval
and asserts `access_denied`.

The approval is also **bound to the one request the operator saw**. The consent
form embeds only an opaque transaction id; the server holds the request itself,
and on completion the provider requires the SDK-parsed parameters to match the
approved transaction field-for-field (client, redirect URI, resource, PKCE
challenge, state). This closes a HIGH-severity gap where a form that carried the
client-controlled authorize query in a hidden field let the operator approve a
different transaction than the one displayed. The client's `state` is returned
byte-for-byte; the internal approval suffix is matched by probing for a live
handle, not by looking for `#`, so a state that legitimately contains `#` still
round-trips.

Rejected alternatives:

- **Auto-approve.** Forbidden by the charter and ADR 0001; it is not
  authentication.
- **Pre-registered client allow-list.** Requires knowing ChatGPT's client id
  before registration, which dynamic registration does not provide; brittle and,
  because client ids are not secrets, weaker than a consent gate.
- **Full user identity / OIDC federation.** Out of scope: it needs an IdP and a
  session model this project does not have.

### 2. PKCE mandatory, public clients only

A token request without `code_challenge` is refused. Clients register as public
(`token_endpoint_auth_method: none`) via dynamic registration; there is no
client secret to leak. PKCE (`S256`) is what binds the code to the client.

### 3. Single-use codes and rotating refresh tokens

An authorization code is deleted on exchange; a refresh token rotates on use.
Replaying either yields `invalid_grant`.

### 4. Tokens are resource-bound

An access token is bound to `public_base_url` + `mcp_path`. A token presented
for a different resource is rejected, so it cannot be replayed against another
deployment.

### 5. In-memory store, bounded and honest about it

Codes, tokens, and approvals live in process memory. This is sufficient for the
single-instance deployment the bridge targets, and it means a restart invalidates
issued tokens (the client simply re-runs the grant). A shared store is a
follow-up for multi-replica deployments, alongside the shared rate limiter ADR
0003 already lists.

## Consequences

### Positive

- ChatGPT's only supported credential path is now available, and was verified
  end to end (discovery → registration → consent → token → a real task).
- Bearer remains for IDE/CLI clients; neither mode weakens the other.
- The consent gate is provable, not asserted: removing it fails a test.

### Tradeoffs

- A live ChatGPT connection still needs reachability (a public HTTPS ingress or
  OpenAI Secure MCP Tunnel). OAuth solves authentication, not reachability.
- In-memory state does not survive a restart or scale horizontally.
- A running defect was found only by executing the flow: the client's `state`
  was being dropped instead of round-tripped, which would break any connector's
  CSRF check. Fixed, with a regression test that fails before the fix.

## Verification

- `src/openhands_connect/tests/test_oauth_authorization_server.py` — discovery,
  registration, PKCE success/failure, consent accept/reject, provider-level
  approval guard, state round-trip, resource binding, refresh rotation,
  revocation.
- `scripts/e2e_deployed.py --auth oauth` — the full flow plus a real task
  against a live Agent Server, on a real socket. Evidence in `docs/SECURITY.md`.

## Addendum (R18): advertised auth methods and public-HTTPS verification

- **Defect found by public-HTTPS verification:** the SDK's
  `/.well-known/oauth-authorization-server` hardcodes
  `token_endpoint_auth_methods_supported` to `client_secret_post` /
  `client_secret_basic`, even though its token handler accepts public clients
  (`token_endpoint_auth_method: none`) — the method ChatGPT registers with. A
  strict client that reads discovery before registering would refuse to
  connect. `build_http_app` now inserts a corrected metadata route ahead of the
  SDK's, advertising `none` as well, keeping every other field identical. Guarded
  by an assertion in the discovery test that fails when the override is removed.
- **Verified over HTTPS, and (R19) over the public internet.** R18 drove the full
  OAuth + MCP + Agent Server path against a publicly trusted HTTPS endpoint
  (Tailscale `serve` terminating TLS in front of a loopback bridge) — but
  `serve` is **tailnet-only**, so R18 did not prove public reachability. R19
  repeated it over **Tailscale `funnel`** and proved reachability from outside
  the tailnet: third-party nodes in three countries got `HTTP 200`, and a client
  pinned to the public ingress IP completed the whole workflow with all security
  negatives holding and the Agent Server still unreachable from the internet.
  See "Verified through public HTTPS" and "Public-internet verification (R19)"
  in `docs/CHATGPT-INTEGRATION.md`. What remains unverified is only ChatGPT's own
  infrastructure dialling the endpoint, which needs a ChatGPT account.
- **Constraint:** an origin-root issuer is required for RFC 8414 discovery to
  resolve; a sub-path mount is not supported. OAuth state remains in-memory, so a
  restart forces re-authorization.

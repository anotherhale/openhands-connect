# Security

## Threat model (initial)

OpenHands Connect bridges an AI client to an execution environment that may read or modify code and run commands. Treat this bridge as a high-trust boundary.

Threats include prompt-injected instructions, unauthorized environment selection, credential exposure, unsafe remote endpoints, task misuse, excessive logs, and accidental high-impact actions.

## Baseline controls

- Bind locally by default during initial development.
- Remote access must be authenticated and encrypted.
- Do not expose raw OpenHands APIs directly to an AI client.
- Use explicit environment identifiers and per-environment policy.
- Keep credentials out of source control, tool output, prompts, and logs.
- Validate and bound task inputs.
- Apply timeouts, cancellation, and resource limits where supported.
- Redact sensitive log content.
- Record task and control actions for audit.
- Deny commit/merge/deploy and other high-impact actions by default unless later explicitly implemented with separate approval controls.

## Approval tiers (proposed)

| Tier | Examples | Default |
|---|---|---|
| Read / observe | List configured environments, health, task status | Allowed for configured targets |
| Task execution | Create task, send follow-up message | Allowed only by environment policy |
| High impact | Commit, PR creation, merge, deployment, destructive operations | Disabled / approval required |

## Credential handling

Configuration should contain credential references, not secrets. The first implementation should use environment variables or a local secure credential source appropriate to the runtime. Never echo credential values in diagnostics.

Each environment resolves its own credential from its own variable. A missing token fails only that environment; it is never filled from another environment, and there is no fallback between environments.

A credential embedded in a URL (`https://user:pass@host`) is refused at load time, and the configuration error shows only the scheme and host so the password is never echoed back. Redaction at the MCP boundary also strips URL userinfo as defence in depth, since `list_environments` returns `base_url`.

## Transport

A remote environment must use `https`. The credential travels in the `X-Session-API-Key` header on every request, so a plaintext remote endpoint would expose the token to anything on the path. `http` is permitted only for loopback hosts (`localhost`, `127.0.0.0/8`, `::1`), where the traffic does not leave the machine.

Loopback detection parses the address rather than matching text, so a lookalike hostname such as `127.0.0.1.nip.io` or `localhost.attacker.example` does not inherit the exemption.

This is enforced by the bridge on its own configuration. It is not a sandbox: the bridge cannot make the upstream server safer than it is, and cannot prevent an operator from reaching that server by other means.

## Serving remote clients (Streamable HTTP)

`--transport http` puts the bridge itself on the network. Because a reachable
gateway can start autonomous agents, it is denied by default rather than
permitted by default.

### Fail-closed startup

A bind to a non-loopback address with no configured credential is refused
**before the socket opens**:

```
http transport bound to '0.0.0.0' requires a bearer token: set
'server.auth_token_env_var' in the config and export that variable, or bind to a
loopback address such as 127.0.0.1
```

Declaring `server.auth_token_env_var` at all means a credential is expected, so
it is also enforced on loopback — a developer who configured auth does not
silently get an anonymous server because the address happened to be local.

Verified against the installed binary, not just in unit tests:

| Configuration | Result |
| --- | --- |
| `host: 0.0.0.0`, no token | exits non-zero with the message above |
| `host: 0.0.0.0` + token | serves; unauthenticated `/mcp` is `401`; `/healthz` is `200` |
| `host: 127.0.0.1`, no token | serves anonymously (development) |

### What is enforced on every request

- **Bearer authentication.** Constant-time comparison (`hmac.compare_digest`).
  A token shorter than `MIN_BEARER_TOKEN_LENGTH` is refused at construction, so
  a guessable secret fails at startup rather than quietly protecting nothing.
- **DNS-rebinding protection.** A request whose `Host` header is neither the
  configured public host, the bind address, nor loopback is rejected (`421`).
  This stops a hostile page from pointing a name it controls at the server and
  driving it from a browser that can reach loopback.
- **Rate limiting.** Per-client, to bound the cost of an agent-starting
  endpoint being hammered. The budget is keyed on the TCP peer address, *not* on
  `X-Forwarded-For`, unless the operator explicitly opts into proxy trust (see
  below) — otherwise a client that can reach the port would rotate the header
  and reset its own budget.
- **Forwarded headers are not trusted by default.** `X-Forwarded-Proto`,
  `X-Forwarded-For`, and `X-Real-IP` are ignored unless
  `trust_forwarded_proto: true` **and** `trusted_proxy_ips` names the proxy
  address(es). Turning the flag on without naming a proxy is refused at load
  time, because uvicorn's own "trust the direct peer" default is precisely the
  spoofing case. This was a real bypass: with the old default, five requests
  with a rotating `X-Forwarded-For` were all admitted under a 2/min limit.
  A regression test now drives the production uvicorn config on a real socket
  and asserts the third request is `429`.
- A present `Origin` header that is not a configured origin is rejected
  (`403`), so a browser page on another site cannot drive the server even if it
  can reach the port. Non-browser clients send no `Origin` and are unaffected.
- **A public URL must be `https`.** A plaintext `public_base_url` on a
  non-loopback host is refused, for the same reason a plaintext upstream is:
  the bearer token would cross the wire in clear text.

### The health route is intentionally unauthenticated

A load balancer or container orchestrator cannot present a credential, so
`/healthz` answers without one. It therefore discloses only liveness and the
transport/auth *mode* — never an environment id, a version, or whether a
credential is present. A test asserts that it leaks no configuration.

## Deployment

`Dockerfile` and `docker-compose.example.yml` describe the reference deployment.
The controls that matter, and why:

- **Non-root, fixed uid.** A bridge that can start an agent must not also be
  able to rewrite its own code.
- **No secret in the image.** No credential is baked in and none is declared as
  `ENV`, so nothing secret appears in image layers or `docker history`. The
  bearer token and each session key are read from the process environment at
  call time. `.dockerignore` excludes `config/`, `.env*`, and key files so a
  build cannot absorb a real operator configuration.
- **Configuration is mounted read-only**, not copied: environments and bind
  settings differ per deployment and must not be frozen into an image.
- **The published port is bound to host loopback** in the compose example.
  Reaching it from anywhere else requires a TLS-terminating ingress or a
  tunnel, both of which terminate authentication before requests arrive.
- **`read_only` root filesystem, `cap_drop: ALL`,
  `no-new-privileges`** in the compose example, with a small `tmpfs` for the
  temp directory.

The container binds `0.0.0.0` *inside* its own namespace on purpose — that is
how a container accepts traffic. The bearer requirement above is what makes
that bind safe, which is why publishing the port without a token is impossible
rather than merely discouraged.

**Status: built and exercised as a running container.** Docker 29.9.2 with
`python:3.13-slim`, image ~267 MB. The following were observed on the running
container rather than inferred:

| Property | Evidence |
| --- | --- |
| Non-root | `id` reports `uid=10001(connect)`, no supplementary groups |
| Fail-closed, no config | `exit 2`, `config file not found: /etc/openhands-connect/environments.yaml` |
| Fail-closed, routable bind without token | `exit 2`, refuses to start |
| Health endpoint | `GET /healthz` → `200`, body names no environment, host, or version of upstream |
| Unauthenticated MCP call | `401` |
| Wrong bearer token | `401` |
| Foreign `Host` header (DNS rebinding) | `421 Misdirected Request` |
| Foreign `Origin` header | `403`; same-origin and absent `Origin` accepted |
| Spoofed `X-Forwarded-For` (rotating) | ignored by default; limiter still reaches `429` (real-socket test) |
| 2 MB request body | `413` |
| 125 requests against a 120/min budget | first 120 admitted, then `429` |
| Graceful shutdown (`SIGTERM`) | lifespan teardown logged, `exit 0` |
| Audit log | written, contains neither the bearer token nor the upstream credential |
| No baked secrets | image env carries no credential; `GPG_KEY` is the public python-image key |

OAuth-mode checks, run against a live bridge on `127.0.0.1:8790` in front of a
live Agent Server (the flow `scripts/e2e_deployed.py --auth oauth` performs):

| Property | Evidence |
| --- | --- |
| Authorization-server metadata (RFC 8414) | `GET /.well-known/oauth-authorization-server` → `200`, issuer/authorize/token/register advertised, `S256` present |
| Protected-resource metadata (RFC 9728) | `GET /.well-known/oauth-protected-resource/mcp` → `200`, `resource` == endpoint |
| 401 carries discovery hint | `WWW-Authenticate` includes `resource_metadata=` |
| Public-client registration | `POST /register` → `201`, `token_endpoint_auth_method: none`, no secret |
| Consent required | `GET /authorize` → `200` consent form; no redirect, no code |
| Wrong pairing code | consent POST → `401` (constant-time compare) |
| Full grant | consent → code → `/token` → `200` `Bearer`, `expires_in=3600`, refresh token |
| Access token works | `initialize` + `tools/list` + a real task over the token (task `3f60404c`, `running -> completed`) |
| No secret leakage | pairing code and upstream key absent from bridge log and evidence JSON |

**Two defects were found by running it, not by reading it**, and both are fixed
and covered by mutation-checked tests:

1. `OH_CONNECT_HTTP_PORT` was advertised by the Dockerfile ENV and probed by the
   healthcheck, but the application never read it. Starting the container on a
   different port made it bind one port while the healthcheck probed another, so
   a perfectly healthy container reported `unhealthy`. The variable is now
   honoured with `--port` > `OH_CONNECT_HTTP_PORT` > config-file precedence, and
   the image no longer passes `--port` in `CMD` (a flag would outrank the
   variable and reintroduce the same split).
2. Every successful `create_task` audit row recorded `task_id: null`, because the
   id was only accepted if known before the call. The audit trail could not
   answer "which task did the bridge start". The created task's id is now filled
   in from the result.

**Still unverified:** the image is not built in CI (the hosted workflow has no
container build), so a specific digest is not reproducible from the repository;
and no TLS-terminating ingress has been exercised in front of it. A *full task
lifecycle through the container* against an Agent Server was also not possible
in the validation environment: Docker Desktop on macOS does not route a container
to the host's loopback, and the bridge correctly refuses plaintext `http` to any
non-loopback host — so a container run with `base_url: http://host.docker.internal:18000`
exits with the plaintext-to-remote refusal, which is the control working. The
container was validated for MCP handshake, tool discovery, the `401` boundary,
and environment listing; the full lifecycle was validated against the same
server reached directly. A real deployment names an `https://` Agent Server.

**Audit limitation, stated rather than papered over:** every audit event records
`principal: "local"`. With a single shared bearer token there is no per-caller
identity to record, so the trail attributes operations to the bridge, not to a
person. A deployment that needs per-caller attribution must put an authenticating
proxy in front and forward a verified identity; the bridge does not invent one.

## ChatGPT and other cloud clients

ChatGPT cannot reach `localhost`, a LAN address, or an SSH forward, and its
custom-connector UI accepts OAuth or no authentication — not a static bearer
token. The bridge therefore ships an OAuth 2.1 authorization-server mode
(`server.oauth_enabled`) that ChatGPT can complete, and it still needs a public
HTTPS endpoint or OpenAI's Secure MCP Tunnel for reachability. See
`docs/CHATGPT-INTEGRATION.md`; that document is explicit about which parts are
verified and which are not.

### OAuth mode: what the security model rests on

The authorization server exists to let a cloud client authenticate *without* a
pre-shared secret. Its safety comes from six properties, each covered by a test
that fails if the property is removed:

1. **Consent is a real decision, made in the provider, and bound to one request.**
   `authorize` refuses unless the request carries a single-use approval that the
   operator minted by presenting a pairing code (`OH_CONNECT_PAIRING_CODE`) out
   of band. The pairing code never travels to the client; only the approval
   handle does, and only once. A test drives `authorize` directly with no
   approval and asserts `access_denied`, so removing the consent middleware
   cannot silently turn the bridge into an auto-approving server.
2. **The approval is bound to the exact request the operator saw.** The consent
   form embeds only an opaque transaction id — never the client-controlled
   authorize query — and the server holds the request itself. On completion the
   provider recomputes the transaction from the parameters the SDK parsed and
   requires an exact match on client, redirect URI, resource, PKCE challenge, and
   client `state`; any difference is `access_denied`. So a tampered hidden field
   can only name a transaction that does not exist, and an approval for one
   request cannot be reused to complete a different one (a real HIGH-severity
   defect found in review and fixed; see `test_approval_rejected_when_bound_parameter_changes`).
3. **PKCE is mandatory.** A token request without a `code_challenge` is refused
   with `invalid_request`; the SDK verifies the verifier against the stored
   challenge and a wrong verifier yields `invalid_grant`.
4. **Codes and refresh tokens are single-use, and rotation is scoped.** An
   authorization code is deleted on exchange and a refresh token rotates on use,
   so replaying either yields `invalid_grant`. Rotation revokes only the access
   token paired with the presented refresh token — a second, independently
   issued grant for the same client (e.g. another device) keeps working, rather
   than every token for the client being killed.
5. **The consent and authorize surfaces are resource-bounded.** The consent form
   body is read incrementally and refused above a small cap (16 KiB, `413`);
   repeated wrong pairing codes count against a per-client, time-windowed budget
   that imposes a temporary `429` lockout, so neither the form nor the code can
   be used for unbounded work or password grinding.
6. **Tokens are scoped to this resource.** An access token is bound to
   `public_base_url` + `mcp_path`; a token loaded for a different resource is
   rejected, so a token from one deployment cannot be replayed against another.

The client's own `state` round-trips verbatim through the consent step — an
opaque approval handle is carried in an internal suffix that is stripped before
the callback, and `#`-bearing states are matched by probing for a *live* handle
rather than by string shape. A connector's CSRF check therefore holds for any
state value. This was a real defect found while running the live flow, not by
reading the code: the fix and its regression test are in `oauth.py` /
`test_client_state_is_returned_byte_for_byte`.

The pairing code, bearer token, and upstream credential are all read from the
process environment at call time and never written to a config file, log, or the
evidence JSON. Rate limiting, `Host`/`Origin` validation, forwarded-header trust,
and the request-size cap apply in OAuth mode exactly as in bearer mode, because
they sit in front of the auth layer.

### Re-verified over HTTPS (R18, tailnet) and public internet (R19)

All six properties above, plus the negatives around them, were re-run against a
real TLS-terminating ingress in front of a loopback bridge rather than only
loopback, and held: no token / bad token / wrong-audience token / bad `Origin` /
spoofed `X-Forwarded-*` all `401`; forged consent `400`; pairing lockout `429`
after the failure budget; unregistered client `400`; oversized body `413`; code
reuse and wrong PKCE `400`; and the error bodies carried no secret, internal
host, or port. Token refresh and re-initialization worked through the same
endpoint. The evidence tables are in `docs/CHATGPT-INTEGRATION.md`.

R18 ran this over a **tailnet-restricted** `tailscale serve` origin (a publicly
trusted certificate, but not reachable from the internet). **R19 repeated the
whole set over a public `tailscale funnel` origin and proved reachability from
outside the tailnet** — third-party nodes in Indonesia, India and Iran each got
`HTTP 200` from the public ingress IPs, and a client pinned to that IP completed
the full OAuth + MCP + Agent Server workflow (22/22) with all 13 security
negatives holding. Critically, public exposure did **not** widen the blast
radius: only the `:8443` HTTPS origin is funneled; the Agent Server (`:18000`)
and the raw bridge (`:8765`) were refused from the public IPs. See
"Public-internet verification (R19)" in `docs/CHATGPT-INTEGRATION.md`.

Two deployment facts worth knowing, both documented rather than worked around:

- **Discovery needs an origin-root issuer.** The SDK serves authorization-server
  metadata at the bare `/.well-known/oauth-authorization-server`; a sub-path
  mount does not resolve, so the bridge gets its own origin.
- **OAuth state is in-memory.** A restart drops clients, consent transactions,
  grants, and refresh tokens; a connected client must re-authorize afterward.
  There is no durable grant store yet, and the docs say so rather than implying
  otherwise.

## Logging

Audit logs should prefer metadata (environment ID, task ID, action, result, timestamp) over raw task prompts or outputs. Any payload logging must be explicitly configured and redacted.

## Reporting

Please report vulnerabilities privately to the maintainers. Do not publish sensitive details in public issues.

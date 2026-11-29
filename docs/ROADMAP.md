# Roadmap

## v0.1 — Safe functional bridge

Delivered across PRs #4, #10, #11, #13 and #14.

- [x] Repository foundation and project documentation.
- [x] Runtime/language decision and ADR.
- [x] Configuration model for named environments.
- [x] Provider contract.
- [x] OpenHands adapter.
- [x] Environment listing and health tools.
- [x] Task creation, status, logs, messaging, cancellation.
- [x] Policy checks and audit events.
- [x] Mock-based contract and lifecycle tests.
- [x] Local setup and sanitized configuration examples.

## v0.2 — Remote connectivity

- [x] Validate supported remote OpenHands deployment patterns.
  An `https://` Agent Server is reachable directly; no relay is needed when it
  is network-addressable from the client.
- [x] Transport security: TLS required for any non-loopback `base_url`.
- [x] Multiple named environments with per-environment credentials and no failover.
- [x] Connection diagnostics and clearer failure classification.
  A transport failure is reported as one of a fixed set of phrases (TLS
  rejection, DNS failure, closed port, no response) instead of an exception
  class name, so the caller learns the kind of failure without the raw upstream
  text — which can contain a host or URL — reaching tool output.
- [x] Serve remote MCP clients over Streamable HTTP (`--transport http`), with a
  bearer token, DNS-rebinding protection, per-client rate limiting, and
  fail-closed startup: a non-loopback bind with no configured credential is
  refused before the socket opens. Verified end to end against a live Agent
  Server — the agent's file side effect is asserted, not just its status.
- [x] Reference container deployment (`Dockerfile`, `docker-compose.example.yml`)
  with a non-root user, no credential in the image, a read-only root filesystem,
  and a loopback-published port. Built and run: the container serves `/healthz`,
  `401`s an unauthenticated MCP call, `421`s a foreign `Host`, `413`s an
  oversized body, rate-limits to `429`, exits `0` on `SIGTERM`, and completes a
  real task lifecycle against a live Agent Server through
  `scripts/e2e_deployed.py`. See the evidence table in
  [SECURITY.md](SECURITY.md).
- [x] Forwarded-header trust is opt-in and names its proxies; the rate limiter
  keys on the TCP peer, not a spoofable `X-Forwarded-For`, and a hostile
  `Origin` is rejected. This closed a real rate-limit bypass (the old default
  trusted `X-Forwarded-For` from loopback). A regression test drives the
  production uvicorn config on a real socket. See
  [ADR 0003](adr/0003-remote-transport-and-auth.md).
- [ ] Secure relay/tunnel design and implementation if needed.
  Blocked on credentials that do not exist in the validation environment.
  Requirement analysis is complete and recorded in
  [CHATGPT-INTEGRATION.md](CHATGPT-INTEGRATION.md): OpenAI Secure MCP Tunnel
  needs a `tunnel_id` and `CONTROL_PLANE_API_KEY`; a public ingress needs an
  HTTPS endpoint. Neither is provisioned here, so no tunnel claim is made.
- [x] OAuth authorization-server mode for ChatGPT. The bridge is now its own
  OAuth 2.1 authorization server when `server.oauth_enabled` is set: it serves
  RFC 8414 authorization-server metadata and RFC 9728 protected-resource
  metadata, supports dynamic client registration for public (`none`) clients,
  requires PKCE (S256), and gates the authorization step on an operator-issued
  pairing code that is never sent to the client. Approval is decided in the
  provider, so an auto-approving `authorize` cannot happen even if the consent
  middleware were removed — see `src/openhands_connect/oauth.py` and
  `test_oauth_authorization_server.py`. Verified live end to end (the whole flow
  plus a real task) with `scripts/e2e_deployed.py --auth oauth`. See
  [CHATGPT-INTEGRATION.md](CHATGPT-INTEGRATION.md) and
  [ADR 0003](adr/0003-remote-transport-and-auth.md).
- [ ] Credential-provider abstraction.

## v0.3 — Client experience and customization

- [ ] Improve tool names, descriptions, and client ergonomics.
- [ ] Custom workflows and configuration hooks.
- [ ] Document extension contract.
- [ ] Optional ChatGPT-oriented app experience, subject to platform support.

## v0.4 — Multi-provider groundwork

- [ ] Formal provider capability descriptors.
- [ ] Add a second provider only when there is a concrete use case.
- [ ] Capability-aware routing without implicit privilege escalation.

## v1.0 — Stable release

- [ ] Compatibility/versioning policy.
- [ ] Security review and threat model.
- [ ] Reliable lifecycle, audit, and cancellation behavior.
- [ ] Documentation, examples, packaging, release automation.
- [ ] Public contribution and support expectations.

## Deferred / intentionally out of scope

- Multi-agent orchestration platform.
- Autonomous PR merge or production deployment.
- Broad admin console.
- Kubernetes requirement.
- Provider marketplace before extension contracts are proven.

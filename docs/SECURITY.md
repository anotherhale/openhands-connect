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
  endpoint being hammered.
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

**Status:** the image has not been built or run in this environment (no Docker
daemon was available). The `pip install --prefix` step it relies on, and the
installed entrypoint, were verified directly; treat the Docker layer itself as
unverified until a build is recorded.

## ChatGPT and other cloud clients

ChatGPT cannot reach `localhost`, a LAN address, or an SSH forward, and its
custom-connector UI accepts OAuth or no authentication — not a static bearer
token. Reaching it needs OpenAI's Secure MCP Tunnel or a public HTTPS ingress.
See `docs/CHATGPT-INTEGRATION.md`; that document is explicit about which parts
are verified and which are not.

## Logging

Audit logs should prefer metadata (environment ID, task ID, action, result, timestamp) over raw task prompts or outputs. Any payload logging must be explicitly configured and redacted.

## Reporting

Please report vulnerabilities privately to the maintainers. Do not publish sensitive details in public issues.

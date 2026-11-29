"""Remote MCP transport (Streamable HTTP).

This module is the only place that knows how the MCP server is *served*. The
tool surface and the service layer are transport-agnostic: both stdio and HTTP
drive the same ``MCPServer`` instance built by ``build_server``, so no handler
is duplicated and no policy check is skipped by choosing a transport.

Why the SDK's transport rather than a hand-written ASGI app: the Streamable
HTTP session protocol (session ids, resumability, SSE framing) is easy to get
subtly wrong, and a subtle mistake is a protocol-interop bug rather than a
visible failure. ``MCPServer.streamable_http_app`` supplies it, along with DNS
rebinding protection and bearer-token enforcement, both of which this module
configures rather than reimplements.

Security posture, in order of precedence:

1. Nothing is served over HTTP unless HTTP was explicitly selected. There is no
   fallback from stdio, and no fallback to an unauthenticated socket.
2. A non-loopback bind address requires a bearer token. An operator cannot
   publish a task-execution gateway on a routable interface without a
   credential, because that is the one misconfiguration that is both easy and
   expensive.
3. The health endpoint is deliberately unauthenticated and deliberately empty of
   detail: it answers a load balancer, not a stranger, so it reports liveness
   and identity only — never an environment id, credential state, or version
   matrix that would help reconnaissance.
"""

from __future__ import annotations

import hmac
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import uvicorn
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from openhands_connect.domain.errors import ConfigurationError
from openhands_connect.domain.models import is_loopback_host
from openhands_connect.oauth import ConsentMiddleware, ConsentOAuthProvider

LOGGER = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
DEFAULT_MCP_PATH = "/mcp"
DEFAULT_HEALTH_PATH = "/healthz"
DEFAULT_MAX_REQUEST_BODY_BYTES = 1_048_576
DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS = 1800.0
DEFAULT_MAX_SESSIONS = 256
DEFAULT_RATE_LIMIT_PER_MINUTE = 120

#: A bearer token shorter than this is treated as a misconfiguration rather
#: than accepted. It cannot be distinguished from a placeholder or a typo, and
#: this gateway can start an agent that edits files.
MIN_BEARER_TOKEN_LENGTH = 16


class HttpSettings(BaseModel):
    """Validated settings for the remote transport.

    Validation happens at load time and fails closed: an operator hears about a
    publishable-without-auth bind, a plaintext public URL, or a missing token
    when the process starts, not when the first request arrives.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    host: str = DEFAULT_HOST
    port: int = Field(default=DEFAULT_PORT, ge=1, le=65535)
    mcp_path: str = DEFAULT_MCP_PATH
    health_path: str = DEFAULT_HEALTH_PATH
    #: How the server believes clients reach it. Drives OAuth metadata and the
    #: scheme check; it is never used to route a request.
    public_base_url: str | None = None
    #: Name of the env var holding the bearer token. The value is read at call
    #: time and never stored on this model, so config objects stay loggable.
    auth_token_env_var: str | None = None
    #: Optional external OAuth authorization server. When set, the protected
    #: resource metadata advertised to clients points there instead of at this
    #: server, which has no authorization endpoints of its own.
    oauth_issuer_url: str | None = None
    #: Serve a self-contained OAuth 2.1 authorization server on this bridge so
    #: an MCP client that only speaks OAuth (ChatGPT) can connect without a
    #: tunnel account. When on, ``mcp_path`` is protected by issued access
    #: tokens instead of a static bearer token, and ``auth_token_env_var`` is
    #: ignored. Enabling it requires ``public_base_url`` (an absolute URL the
    #: client can reach) and an operator pairing code at startup.
    oauth_enabled: bool = False
    #: Name of the env var holding the operator pairing code that approves a
    #: client at the consent step. Read at startup; the value is never stored on
    #: this model. Required when ``oauth_enabled`` is true.
    oauth_pairing_code_env_var: str | None = None
    #: Access-token lifetime in seconds. Short so a leaked token has a small
    #: window; the client refreshes transparently.
    oauth_access_token_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    #: Honour ``X-Forwarded-Proto``/``X-Forwarded-For`` from a reverse proxy.
    #: Off by default and, when on, honoured only from the addresses in
    #: ``trusted_proxy_ips`` — see ``_effective_trusted_proxies`` for why an
    #: unconditional trust is a rate-limit bypass rather than a convenience.
    trust_forwarded_proto: bool = False
    #: Peer addresses whose forwarded headers are believed. Required (non-empty)
    #: when ``trust_forwarded_proto`` is on: with no explicit list there is no
    #: way to tell a real proxy from a client reaching the port directly.
    trusted_proxy_ips: list[str] = Field(default_factory=list)
    allowed_hosts: list[str] = Field(default_factory=list)
    allowed_origins: list[str] = Field(default_factory=list)
    max_request_body_bytes: int = Field(
        default=DEFAULT_MAX_REQUEST_BODY_BYTES, ge=1024, le=16 * 1024 * 1024
    )
    session_idle_timeout_seconds: float = Field(
        default=DEFAULT_SESSION_IDLE_TIMEOUT_SECONDS, gt=0, le=86400
    )
    max_sessions: int = Field(default=DEFAULT_MAX_SESSIONS, ge=1, le=10000)
    keep_alive_timeout_seconds: int = Field(default=65, ge=1, le=600)
    #: Requests allowed per client per minute on the MCP path. 0 disables the
    #: limiter, which is only sensible behind a proxy that already limits.
    rate_limit_per_minute: int = Field(default=DEFAULT_RATE_LIMIT_PER_MINUTE, ge=0)

    @field_validator("mcp_path", "health_path")
    @classmethod
    def _absolute_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("path must start with '/'")
        if value in {"/", ""}:
            raise ValueError("path must name an endpoint, not the root")
        return value

    @field_validator("auth_token_env_var")
    @classmethod
    def _env_var_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not value.strip():
            # An empty name would read as "no token configured" and silently
            # downgrade an authenticated listener to an anonymous one.
            raise ValueError("auth_token_env_var must name a variable, or be omitted")
        return value

    @field_validator("public_base_url")
    @classmethod
    def _validate_public_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from urllib.parse import urlsplit

        parts = urlsplit(value)
        if parts.scheme not in {"https", "http"} or not parts.hostname:
            raise ValueError("public_base_url must be an absolute http(s) URL")
        if parts.scheme == "http" and not is_loopback_host(parts.hostname):
            raise ValueError(
                "public_base_url must be https for a non-loopback host: the bearer "
                "token would otherwise travel in clear text"
            )
        return value.rstrip("/")

    def requires_auth(self) -> bool:
        """A credential is mandatory unless the listener is loopback-only."""
        return self.auth_token_env_var is not None or not is_loopback_host(self.host)

    @model_validator(mode="after")
    def _forwarded_trust_is_explicit(self) -> HttpSettings:
        # Turning forwarded-header trust on without naming a proxy is the exact
        # shape of the bypass: uvicorn would then believe X-Forwarded-For from
        # any directly-connected client, and the rate limiter keys on the
        # spoofable value. Refuse it at load time instead of failing open.
        if self.trust_forwarded_proto and not self.trusted_proxy_ips:
            raise ValueError(
                "trust_forwarded_proto requires trusted_proxy_ips: forwarded headers "
                "are only safe to honour from a named proxy address, otherwise a "
                "direct client can spoof its address and evade the rate limiter"
            )
        return self

    @model_validator(mode="after")
    def _oauth_is_self_consistent(self) -> HttpSettings:
        if not self.oauth_enabled:
            return self
        # An OAuth server advertises absolute endpoint URLs in its metadata; a
        # relative issuer would make ChatGPT fail discovery. Require the public
        # base URL up front rather than discovering it at the first redirect.
        if not self.public_base_url:
            raise ValueError(
                "oauth_enabled requires public_base_url: the authorization server "
                "advertises absolute endpoints its clients must be able to reach"
            )
        if not self.oauth_pairing_code_env_var:
            raise ValueError(
                "oauth_enabled requires oauth_pairing_code_env_var: without a consent "
                "secret any client that reaches /authorize could obtain a token"
            )
        return self


class StaticTokenVerifier:
    """Bearer verifier for a single operator-provisioned token.

    This is the minimum robust mechanism for a first release: one token, one
    deployment, rotated by restarting with a new value. Clients that can hold a
    static credential (IDE, CLI, Inspector) use this. A cloud client that cannot
    — ChatGPT's connectors accept only OAuth — uses the OAuth mode in
    ``openhands_connect.oauth`` instead; the two modes are mutually exclusive.
    """

    def __init__(self, token: str) -> None:
        if len(token) < MIN_BEARER_TOKEN_LENGTH:
            raise ConfigurationError(
                f"bearer token is too short (minimum {MIN_BEARER_TOKEN_LENGTH} characters); "
                "generate one with `python -c 'import secrets;"
                "print(secrets.token_urlsafe(32))'`"
            )
        self._token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        # compare_digest keeps the comparison time independent of how many
        # leading characters matched, so the endpoint cannot be used as a
        # character-at-a-time oracle.
        if not hmac.compare_digest(token, self._token):
            return None
        return AccessToken(token=token, client_id="openhands-connect", scopes=[])


@dataclass
class _ClientWindow:
    started: float
    count: int


@dataclass
class RateLimiter:
    """Fixed-window per-client limiter for the MCP path.

    A fixed window is deliberate: a sliding window costs more state per client
    for no material benefit here, where the aim is to stop a runaway client or a
    credential-stuffing loop, not to shape traffic precisely.
    """

    limit_per_minute: int
    _windows: dict[str, _ClientWindow] = field(default_factory=dict)
    _window_seconds: float = 60.0

    def allow(self, client: str, now: float | None = None) -> bool:
        if self.limit_per_minute <= 0:
            return True
        current = time.monotonic() if now is None else now
        window = self._windows.get(client)
        if window is None or current - window.started >= self._window_seconds:
            self._windows[client] = _ClientWindow(started=current, count=1)
            return True
        if window.count >= self.limit_per_minute:
            return False
        window.count += 1
        return True


class RateLimitMiddleware:
    """Pure ASGI middleware so SSE responses are never buffered.

    ``BaseHTTPMiddleware`` would wrap the response body, which breaks the
    long-lived event stream the transport relies on, so this passes messages
    through untouched.
    """

    def __init__(self, app: ASGIApp, *, path: str, limiter: RateLimiter) -> None:
        self.app = app
        self.path = path
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self.path):
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        key = client[0] if client else "unknown"
        if not self.limiter.allow(key):
            await _send_json(
                send, 429, {"error": "rate_limited", "error_description": "Too many requests"}
            )
            return
        await self.app(scope, receive, send)


async def _send_json(send: Send, status: int, body: dict[str, Any]) -> None:
    import json

    payload = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(payload)).encode()),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": payload})


def _effective_hosts(settings: HttpSettings) -> list[str]:
    """Hosts to accept in the Host header.

    The bind host and the public host are always included, plus the loopback
    forms, so a health check from the same machine is not rejected. Anything
    else must be listed explicitly: with DNS rebinding protection on, an
    unlisted Host is refused, which is what stops a page on another origin from
    resolving a hostile name to this server and driving it.
    """
    hosts: list[str] = list(settings.allowed_hosts)
    for host in (settings.host, "127.0.0.1", "localhost", "[::1]"):
        if not host:
            continue
        for port in ("", f":{settings.port}"):
            candidate = f"{host}{port}"
            if candidate not in hosts:
                hosts.append(candidate)
    if settings.public_base_url:
        from urllib.parse import urlsplit

        parts = urlsplit(settings.public_base_url)
        if parts.netloc and parts.netloc not in hosts:
            hosts.append(parts.netloc)
        if parts.hostname and parts.hostname not in hosts:
            hosts.append(parts.hostname)
    return hosts


def _effective_origins(settings: HttpSettings) -> list[str]:
    origins: list[str] = list(settings.allowed_origins)
    for host in ("127.0.0.1", "localhost", "[::1]"):
        for port in ("", f":{settings.port}"):
            for scheme in ("http", "https"):
                candidate = f"{scheme}://{host}{port}"
                if candidate not in origins:
                    origins.append(candidate)
    if settings.public_base_url and settings.public_base_url not in origins:
        origins.append(settings.public_base_url)
    return origins


def _issuer_and_resource(settings: HttpSettings) -> tuple[str, str]:
    """OAuth metadata advertised to MCP clients.

    Both fields are required by the SDK's ``AuthSettings`` even when no OAuth
    authorization server is in play, because the bearer middleware is only
    wired when ``auth`` is present. When ``oauth_issuer_url`` is unset the
    server advertises itself as the issuer; the metadata then documents a
    resource with no authorization endpoints, which is honest for a
    static-token deployment and can be pointed at a real IdP with one setting.
    """
    resource = f"{settings.public_base_url or f'http://{settings.host}:{settings.port}'}{settings.mcp_path}"
    issuer = (
        settings.oauth_issuer_url
        or settings.public_base_url
        or f"http://{settings.host}:{settings.port}"
    )
    return issuer, resource


def _oauth_auth_settings(settings: HttpSettings) -> AuthSettings:
    """AuthSettings for the self-contained OAuth mode.

    The issuer is this server's own public base URL (it *is* the authorization
    server), and the resource server URL is the ``/mcp`` endpoint ChatGPT will
    call. Dynamic client registration is on so ChatGPT can register itself;
    public clients (``token_endpoint_auth_method: none``) are allowed, which is
    what ChatGPT uses with PKCE.
    """
    from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions

    _issuer, resource = _issuer_and_resource(settings)
    issuer = settings.public_base_url or _issuer
    return AuthSettings.model_validate(
        {
            "issuer_url": issuer,
            "resource_server_url": resource,
            "validate_token_resource": False,
            "client_registration_options": ClientRegistrationOptions(
                enabled=True,
                default_scopes=[],
            ),
            "revocation_options": RevocationOptions(enabled=True),
        }
    )


def resolve_auth(
    settings: HttpSettings, token: str | None
) -> tuple[AuthSettings | None, TokenVerifier | None]:
    """Build the ``(auth, verifier)`` pair for ``MCPServer``'s constructor.

    Two mutually exclusive modes:

    * **Static bearer** (default): one operator token, verified by
      ``StaticTokenVerifier``. Correct for clients you control.
    * **OAuth 2.1** (``oauth_enabled``): the bridge becomes its own
      authorization server. The token verifier is derived from the provider, so
      the bearer middleware validates issued access tokens. This is the mode a
      ChatGPT connector can actually complete, because its UI offers OAuth but
      has no field for a static token.

    The MCP SDK wires its bearer middleware only when ``AuthSettings`` is passed
    at construction, so auth is a property of the server object. This helper keeps
    the pairing in one place. ``None`` is legal only for a loopback bind with
    neither mode; the check is repeated so a programmatic caller cannot bypass
    ``HttpSettings``.

    In OAuth mode the MCP SDK derives the token verifier from the provider itself
    (built by ``build_oauth_provider`` and passed to ``build_server`` as
    ``auth_server_provider``) and rejects a server built with a separate
    verifier, so this returns ``None`` for the verifier in that mode.
    """
    if settings.oauth_enabled:
        return _oauth_auth_settings(settings), None

    if token is None:
        if settings.requires_auth():
            raise ConfigurationError(
                f"refusing to serve on {settings.host!r} without a bearer token: set "
                "auth_token_env_var and export that variable, or bind to 127.0.0.1"
            )
        return None, None

    issuer, resource = _issuer_and_resource(settings)
    return (
        AuthSettings.model_validate(
            {
                "issuer_url": issuer,
                "resource_server_url": resource,
                "validate_token_resource": False,
            }
        ),
        StaticTokenVerifier(token),
    )


def build_oauth_provider(settings: HttpSettings, pairing_code: str | None) -> ConsentOAuthProvider:
    """The provider instance to hand to ``build_server(auth_server_provider=...)``.

    Kept separate from ``resolve_auth`` because the server object needs the
    provider directly (to build the SDK auth routes), while the verifier it also
    needs is derived from the same provider.
    """
    return ConsentOAuthProvider(
        resource=_issuer_and_resource(settings)[1],
        pairing_code=pairing_code,
        access_token_ttl=float(settings.oauth_access_token_ttl_seconds),
    )


def _public_client_metadata_route(settings: HttpSettings) -> Route:
    """Serve authorization-server metadata that advertises public clients.

    The SDK's own ``/.well-known/oauth-authorization-server`` hardcodes
    ``token_endpoint_auth_methods_supported`` to the two secret-based methods.
    Its token handler nevertheless accepts ``token_endpoint_auth_method: none``
    (what ChatGPT's public client registers with), so the advertised list
    understates what the server actually supports — a strict client that reads
    the metadata first would refuse to register. Rather than fork the SDK, this
    route is inserted ahead of it (Starlette matches in order) and re-emits the
    same document with ``none`` added. Every other field is copied from the
    SDK's published metadata so the two cannot drift.
    """
    from mcp.server.auth.routes import build_metadata, cors_middleware
    from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
    from pydantic import AnyHttpUrl

    issuer = settings.public_base_url or f"http://{settings.host}:{settings.port}"
    metadata = build_metadata(
        issuer_url=AnyHttpUrl(issuer),
        service_documentation_url=None,
        client_registration_options=ClientRegistrationOptions(enabled=True, default_scopes=[]),
        revocation_options=RevocationOptions(enabled=True),
    )
    document = metadata.model_dump(mode="json", exclude_none=True)
    # AnyHttpUrl normalises a bare origin to a trailing slash; the SDK advertises
    # the configured string verbatim, so restore it to keep the issuer identical
    # to the URL clients were given (and to what the SDK's route would emit).
    document["issuer"] = issuer
    methods = ["none", *document.get("token_endpoint_auth_methods_supported", [])]
    document["token_endpoint_auth_methods_supported"] = methods

    async def metadata_endpoint(_request: Request) -> JSONResponse:
        return JSONResponse(document, headers={"cache-control": "no-store"})

    return Route(
        "/.well-known/oauth-authorization-server",
        # Reuse the SDK's CORS wrapper so a browser-based client (MCP Inspector)
        # still gets the same headers the SDK's own metadata route would send.
        endpoint=cors_middleware(metadata_endpoint, ["GET", "OPTIONS"]),
        methods=["GET", "OPTIONS"],
    )


def build_http_app(
    server: MCPServer,
    settings: HttpSettings,
    *,
    oauth_provider: ConsentOAuthProvider | None = None,
) -> Starlette:
    """Build the Starlette app that serves ``server`` over Streamable HTTP.

    Auth must already be on ``server`` (see ``resolve_auth``); it is verified
    here rather than re-applied, because the SDK binds it into the server object
    and a second application would be silently ignored.

    When ``oauth_provider`` is supplied (OAuth mode), a ``ConsentMiddleware`` is
    added so the human approval step sits in front of the SDK's ``/authorize``.
    The provider must be the same instance the server was built with, so the
    consent approval lands in the store the token endpoint reads from.
    """
    if not settings.oauth_enabled and settings.requires_auth() and server.settings.auth is None:
        raise ConfigurationError(
            f"refusing to serve on {settings.host!r} without a bearer token: set "
            "auth_token_env_var and export that variable, or bind to 127.0.0.1"
        )

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=_effective_hosts(settings),
        allowed_origins=_effective_origins(settings),
    )

    # Health is registered as a custom route: those bypass the bearer check by
    # design, which is exactly what a liveness probe needs. It reports identity
    # and liveness only. The SDK's decorator is untyped, so it needs an ignore
    # on its own line; the handler below is fully annotated.
    @server.custom_route(settings.health_path, methods=["GET"], include_in_schema=False)  # type: ignore[untyped-decorator]
    async def health(_request: Request) -> JSONResponse:
        from openhands_connect.mcp_server.server import SERVER_NAME, SERVER_VERSION

        return JSONResponse(
            {
                "status": "ok",
                "name": SERVER_NAME,
                "version": SERVER_VERSION,
                "transport": "streamable-http",
                "auth": "oauth"
                if settings.oauth_enabled
                else ("bearer" if server.settings.auth is not None else "none"),
            },
            headers={"cache-control": "no-store"},
        )

    app: Starlette = server.streamable_http_app(
        streamable_http_path=settings.mcp_path,
        transport_security=security,
        max_request_body_size=settings.max_request_body_bytes,
        session_idle_timeout=settings.session_idle_timeout_seconds,
        max_sessions=settings.max_sessions,
        host=settings.host,
    )

    if settings.rate_limit_per_minute > 0:
        app.add_middleware(
            RateLimitMiddleware,
            path=settings.mcp_path,
            limiter=RateLimiter(settings.rate_limit_per_minute),
        )

    if settings.oauth_enabled and oauth_provider is not None:
        # Insert ahead of the SDK's own metadata route (Starlette matches in
        # registration order) so public clients such as ChatGPT see that
        # `token_endpoint_auth_method: none` is supported, which the SDK's
        # hardcoded metadata omits even though its token handler accepts it.
        app.router.routes.insert(0, _public_client_metadata_route(settings))
        # The consent gate must wrap the whole app: it interposes on
        # GET /authorize (serving the approval form) and owns the form's POST
        # target. It passes every other request, including the SDK's own
        # /authorize?state=<x>#<approval> completion, straight through.
        app.add_middleware(ConsentMiddleware, provider=oauth_provider)
    return app


def build_uvicorn_config(
    app: Any,
    settings: HttpSettings,
    *,
    log_level: str = "info",
) -> uvicorn.Config:
    """The uvicorn config for ``app``, in one place so a test can drive the same one.

    Split out of ``run_http`` because the forwarded-header settings are a
    security control, not a deployment detail: a test that rebuilt the config
    itself could drift from production and pass while production was spoofable.
    """
    # uvicorn's `forwarded_allow_ips=None` trusts the direct peer; an explicit
    # list (or "" to trust nobody) is the only way to keep a directly-connected
    # client from spoofing X-Forwarded-For into the rate-limit key.
    trusted_proxies = ",".join(settings.trusted_proxy_ips) if settings.trust_forwarded_proto else ""
    return uvicorn.Config(
        app,
        host=settings.host,
        port=settings.port,
        log_level=log_level,
        timeout_keep_alive=settings.keep_alive_timeout_seconds,
        # The transport is stateless HTTP; server-header and date disclosure is
        # off because it only aids reconnaissance.
        server_header=False,
        date_header=False,
        proxy_headers=settings.trust_forwarded_proto,
        # Empty string, not None: None means "trust the direct peer", which is
        # exactly the spoofing case this must exclude.
        forwarded_allow_ips=trusted_proxies,
    )


def run_http(
    server: MCPServer,
    settings: HttpSettings,
    *,
    log_level: str = "info",
    oauth_provider: ConsentOAuthProvider | None = None,
) -> None:
    """Serve ``server`` over Streamable HTTP until interrupted.

    ``server`` must already carry its auth settings (built with ``resolve_auth``);
    the app construction verifies that and refuses to serve a routable address
    without a credential. In OAuth mode pass the same ``oauth_provider`` the
    server was built with.
    """
    app = build_http_app(server, settings, oauth_provider=oauth_provider)
    uvicorn.Server(build_uvicorn_config(app, settings, log_level=log_level)).run()


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_MCP_PATH",
    "DEFAULT_PORT",
    "MIN_BEARER_TOKEN_LENGTH",
    "HttpSettings",
    "RateLimitMiddleware",
    "RateLimiter",
    "StaticTokenVerifier",
    "build_http_app",
    "build_oauth_provider",
    "build_uvicorn_config",
    "resolve_auth",
    "run_http",
]

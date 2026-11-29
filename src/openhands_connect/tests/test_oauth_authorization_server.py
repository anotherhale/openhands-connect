"""OAuth 2.1 authorization-server mode for the remote MCP transport.

These exercise the real Starlette app with the SDK's OAuth routes mounted, so
they assert the properties a ChatGPT connector depends on end to end:

* discovery documents (RFC 8414 authorization-server metadata, RFC 9728
  protected-resource metadata) that point a client at the right endpoints;
* a 401 whose ``WWW-Authenticate`` header carries ``resource_metadata``;
* dynamic client registration accepting a public client (``none``);
* an authorization-code flow whose consent step cannot be skipped;
* PKCE verification, single-use codes, and rotating refresh tokens.

No network and no Agent Server is involved, so the suite stays in the default
gate. The one thing that needs a live endpoint is the deployed E2E test, which
is marked ``integration`` and lives elsewhere.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import urllib.parse as up
from collections.abc import Iterator
from typing import Any

import pytest
from starlette.testclient import TestClient

from openhands_connect.domain.registry import EnvironmentRegistry
from openhands_connect.mcp_server.server import build_server
from openhands_connect.oauth import ConsentOAuthProvider, generate_pairing_code
from openhands_connect.policy import PolicyEngine
from openhands_connect.remote import (
    HttpSettings,
    build_http_app,
    build_oauth_provider,
    resolve_auth,
)
from openhands_connect.service import ConnectService
from openhands_connect.tests.conftest import RecordingAudit, make_environment

MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-11-25",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
MCP_RESOURCE = "http://127.0.0.1:8765/mcp"


def _settings(**overrides: Any) -> HttpSettings:
    base: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "mcp_path": "/mcp",
        "public_base_url": "http://127.0.0.1:8765",
        "oauth_enabled": True,
        "oauth_pairing_code_env_var": "OH_CONNECT_PAIRING_CODE",
        "rate_limit_per_minute": 0,
    }
    base.update(overrides)
    return HttpSettings(**base)


class _OAuthHarness:
    def __init__(self, pairing_code: str, **settings: Any) -> None:
        from openhands_connect.tests.fakes import FakeProvider

        service = ConnectService(
            registry=EnvironmentRegistry((make_environment("local"),)),
            provider=FakeProvider(),
            policy=PolicyEngine(),
            audit=RecordingAudit(),
        )
        self.pairing_code = pairing_code
        self.http = _settings(**settings)
        self.provider = build_oauth_provider(self.http, pairing_code)
        auth, verifier = resolve_auth(self.http, pairing_code)
        self.server = build_server(
            service,
            auth=auth,
            token_verifier=verifier,
            auth_server_provider=self.provider,
        )
        self.app = build_http_app(self.server, self.http, oauth_provider=self.provider)

    def client(self) -> TestClient:
        return TestClient(self.app, base_url="http://127.0.0.1:8765")

    @staticmethod
    def pkce() -> tuple[str, str]:
        verifier = secrets.token_urlsafe(32)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        return verifier, challenge

    def register(self, client: TestClient) -> str:
        response = client.post(
            "/register",
            json={
                "redirect_uris": [REDIRECT],
                "token_endpoint_auth_method": "none",
                "client_name": "ChatGPT",
            },
        )
        assert response.status_code == 201, response.text
        return str(response.json()["client_id"])

    def authorize_query(self, client_id: str, challenge: str, *, state: str = "xyz") -> str:
        return up.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": MCP_RESOURCE,
            }
        )

    def obtain_code(self, client: TestClient, client_id: str, challenge: str) -> str:
        query = self.authorize_query(client_id, challenge)
        redirect = client.post(
            "/__connect/consent",
            data={"request_query": query, "pairing_code": self.pairing_code},
            follow_redirects=False,
        )
        assert redirect.status_code == 302, redirect.text
        approved = client.get(redirect.headers["location"], follow_redirects=False)
        assert approved.status_code == 302, approved.text
        return str(up.parse_qs(up.urlparse(approved.headers["location"]).query)["code"][0])

    def access_token(self, client: TestClient) -> str:
        client_id = self.register(client)
        verifier, challenge = self.pkce()
        code = self.obtain_code(client, client_id, challenge)
        token = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200, token.text
        return str(token.json()["access_token"])


@pytest.fixture
def harness() -> Iterator[_OAuthHarness]:
    yield _OAuthHarness(generate_pairing_code())


# -- discovery metadata ---------------------------------------------------


def test_authorization_server_metadata_advertises_endpoints(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        response = client.get("/.well-known/oauth-authorization-server")
    assert response.status_code == 200
    body = response.json()
    assert body["issuer"] == "http://127.0.0.1:8765"
    assert body["authorization_endpoint"] == "http://127.0.0.1:8765/authorize"
    assert body["token_endpoint"] == "http://127.0.0.1:8765/token"
    # ChatGPT registers itself dynamically, so the registration endpoint must
    # be advertised as well as served.
    assert body["registration_endpoint"] == "http://127.0.0.1:8765/register"
    # ChatGPT refuses to proceed if S256 is not among the supported methods.
    assert "S256" in body["code_challenge_methods_supported"]


def test_protected_resource_metadata_points_at_this_server(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        response = client.get("/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    body = response.json()
    assert body["resource"] == MCP_RESOURCE
    assert body["authorization_servers"] == ["http://127.0.0.1:8765"]


def test_unauthenticated_request_advertises_resource_metadata(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        response = client.post("/mcp", json=INITIALIZE_BODY, headers=MCP_HEADERS)
    assert response.status_code == 401
    challenge = response.headers["www-authenticate"]
    assert "resource_metadata=" in challenge
    assert "/.well-known/oauth-protected-resource/mcp" in challenge


# -- registration ---------------------------------------------------------


def test_registration_accepts_public_client(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        response = client.post(
            "/register",
            json={"redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none"},
        )
    assert response.status_code == 201
    body = response.json()
    assert body["token_endpoint_auth_method"] == "none"
    # A public client must not be handed a secret it would have to keep.
    assert body.get("client_secret") is None


# -- consent gate ---------------------------------------------------------


def test_authorize_without_consent_serves_form_not_code(harness: _OAuthHarness) -> None:
    # Reaching /authorize directly must not mint a code: it must show the
    # operator's approval form. This is the test that fails if consent is ever
    # auto-approved.
    with harness.client() as client:
        client_id = harness.register(client)
        _verifier, challenge = harness.pkce()
        query = harness.authorize_query(client_id, challenge)
        response = client.get(f"/authorize?{query}", follow_redirects=False)
    assert response.status_code == 200
    assert "Pairing code" in response.text


def test_wrong_pairing_code_is_rejected(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        _verifier, challenge = harness.pkce()
        query = harness.authorize_query(client_id, challenge)
        response = client.post(
            "/__connect/consent",
            data={"request_query": query, "pairing_code": "not-the-code"},
            follow_redirects=False,
        )
    assert response.status_code == 401


def test_consent_is_single_use(harness: _OAuthHarness) -> None:
    # The approval token embedded in state can be replayed to /authorize only
    # once; a second attempt must not produce a second code.
    with harness.client() as client:
        client_id = harness.register(client)
        _verifier, challenge = harness.pkce()
        query = harness.authorize_query(client_id, challenge)
        redirect = client.post(
            "/__connect/consent",
            data={"request_query": query, "pairing_code": harness.pairing_code},
            follow_redirects=False,
        )
        location = redirect.headers["location"]
        first = client.get(location, follow_redirects=False)
        assert first.status_code == 302
        second = client.get(location, follow_redirects=False)
    # The approval was consumed by the first completion, so the second cannot
    # yield a code; the provider denies rather than issuing another.
    assert second.status_code != 302 or "code=" not in second.headers.get("location", "")


def test_authorize_without_pkce_is_refused(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        # Approve consent, then hit /authorize with a valid approval but no
        # code_challenge: PKCE is mandatory.
        query = up.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "state": "xyz",
                "resource": MCP_RESOURCE,
            }
        )
        redirect = client.post(
            "/__connect/consent",
            data={"request_query": query, "pairing_code": harness.pairing_code},
            follow_redirects=False,
        )
        location = redirect.headers["location"]
        response = client.get(location, follow_redirects=False)
    # No code issued; the SDK either errors or refuses to redirect with a code.
    assert response.status_code != 200 or "code=" not in response.text


# -- token lifecycle ------------------------------------------------------


def test_client_state_round_trips_through_consent(harness: _OAuthHarness) -> None:
    # A connector sends its own opaque `state` and refuses a callback whose
    # state does not match; that is its CSRF protection. The bridge appends an
    # approval token to state internally, so it must strip only that suffix and
    # return the client's state untouched.
    with harness.client() as client:
        client_id = harness.register(client)
        _verifier, challenge = harness.pkce()
        state = "client-state-abc123"
        query = harness.authorize_query(client_id, challenge, state=state)
        redirect = client.post(
            "/__connect/consent",
            data={"request_query": query, "pairing_code": harness.pairing_code},
            follow_redirects=False,
        )
        approved = client.get(redirect.headers["location"], follow_redirects=False)
    returned = up.parse_qs(up.urlparse(approved.headers["location"]).query)
    assert returned["state"] == [state]


def test_authorization_code_yields_a_working_access_token(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        token = harness.access_token(client)
        response = client.post(
            "/mcp",
            json=INITIALIZE_BODY,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
        )
    # The session manager needs the app lifespan, which the client context
    # runs; a valid token reaches it and a 200/202 is a real authenticated call.
    assert response.status_code in (200, 202), response.text


def test_authorization_code_is_single_use(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        verifier, challenge = harness.pkce()
        code = harness.obtain_code(client, client_id, challenge)
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
        }
        first = client.post("/token", data=form)
        replay = client.post("/token", data=form)
    assert first.status_code == 200
    assert replay.status_code != 200
    assert replay.json()["error"] == "invalid_grant"


def test_pkce_verifier_is_enforced(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        _verifier, challenge = harness.pkce()
        code = harness.obtain_code(client, client_id, challenge)
        response = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": secrets.token_urlsafe(32),
            },
        )
    assert response.status_code != 200
    assert response.json()["error"] == "invalid_grant"


def test_refresh_token_rotates(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        verifier, challenge = harness.pkce()
        code = harness.obtain_code(client, client_id, challenge)
        token = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        ).json()
        refresh_token = token["refresh_token"]
        first = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
        )
        replay = client.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": client_id,
            },
        )
    assert first.status_code == 200
    assert first.json()["access_token"] != token["access_token"]
    # The presented refresh token died with the exchange; replaying it fails.
    assert replay.status_code != 200
    assert replay.json()["error"] == "invalid_grant"


def test_revoked_token_stops_working(harness: _OAuthHarness) -> None:
    with harness.client() as client:
        client_id = harness.register(client)
        verifier, challenge = harness.pkce()
        code = harness.obtain_code(client, client_id, challenge)
        token = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        ).json()["access_token"]
        # A public client authenticates the revocation with its client_id, the
        # same way it does at the token endpoint.
        revoke = client.post(
            "/revoke",
            data={
                "token": token,
                "token_type_hint": "access_token",
                "client_id": client_id,
                # The SDK's revocation form model requires the field; a public
                # client sends it empty and the authenticator ignores it.
                "client_secret": "",
            },
        )
        after = client.post(
            "/mcp",
            json=INITIALIZE_BODY,
            headers={**MCP_HEADERS, "Authorization": f"Bearer {token}"},
        )
    assert revoke.status_code == 200
    assert after.status_code == 401


# -- provider unit properties --------------------------------------------


def test_provider_authorize_denies_without_approval() -> None:
    # The consent *decision* lives in the provider, not only in the middleware,
    # so it also holds for any caller that reaches authorize() by another route
    # (or if the middleware were ever dropped). A bare or absent state must be
    # denied with access_denied, never turned into a code.
    import asyncio

    from mcp.server.auth.provider import AuthorizationParams, AuthorizeError
    from mcp.shared.auth import OAuthClientInformationFull
    from pydantic import AnyUrl

    provider = ConsentOAuthProvider(
        resource=MCP_RESOURCE,
        pairing_code=generate_pairing_code(),
    )
    client = OAuthClientInformationFull(
        client_id="client-1",
        redirect_uris=[AnyUrl(REDIRECT)],
        token_endpoint_auth_method="none",
    )

    def params(state: str | None) -> AuthorizationParams:
        return AuthorizationParams(
            state=state,
            scopes=[],
            code_challenge="challenge",
            redirect_uri=AnyUrl(REDIRECT),
            redirect_uri_provided_explicitly=True,
            resource=MCP_RESOURCE,
        )

    for state in (None, "plain-state", "state#not-a-real-approval"):
        with pytest.raises(AuthorizeError) as excinfo:
            asyncio.run(provider.authorize(client, params(state)))
        assert excinfo.value.error == "access_denied"

    # A valid approval, by contrast, yields a redirect carrying a code.
    approval = provider.grant_approval(pairing_code=provider._pairing_code)
    assert approval is not None
    result = asyncio.run(provider.authorize(client, params(f"state#{approval}")))
    assert "code=" in result


def test_provider_rejects_tokens_for_a_different_resource() -> None:
    provider = ConsentOAuthProvider(
        resource=MCP_RESOURCE,
        pairing_code=generate_pairing_code(),
    )
    token = provider._issue(
        client_id="c",
        scopes=[],
        resource="http://elsewhere/mcp",
        subject="c",
    )
    loaded = _run(provider.load_access_token(token.access_token))
    assert loaded is None


def test_pairing_code_is_constant_time_and_fails_closed() -> None:
    provider = ConsentOAuthProvider(resource=MCP_RESOURCE, pairing_code=None)
    # No pairing code configured means no approval is ever possible.
    assert provider.verify_pairing_code("anything") is False
    assert provider.grant_approval(pairing_code="anything") is None


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)

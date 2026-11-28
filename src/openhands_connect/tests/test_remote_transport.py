"""Remote transport (Streamable HTTP) security and behaviour.

These drive the real Starlette app the HTTP transport serves: the bearer
middleware, DNS-rebinding protection, the health route, and the startup
refusal to bind a routable address without a credential. Nothing here needs a
network or an Agent Server, so the suite stays in the default (no-network) gate.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from typing import Any

import pytest
from starlette.testclient import TestClient

from openhands_connect.adapters.openhands import OpenHandsAdapter
from openhands_connect.config import load_config
from openhands_connect.domain.errors import ConfigurationError
from openhands_connect.domain.registry import EnvironmentRegistry
from openhands_connect.mcp_server.server import build_server
from openhands_connect.policy import PolicyEngine
from openhands_connect.remote import (
    MIN_BEARER_TOKEN_LENGTH,
    HttpSettings,
    RateLimiter,
    StaticTokenVerifier,
    build_http_app,
    resolve_auth,
)
from openhands_connect.service import ConnectService
from openhands_connect.tests.conftest import VALID_CONFIG, RecordingAudit, make_environment

TOKEN = "test-token-value-that-is-long-enough"
INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "pytest", "version": "0"},
    },
}
# The transport answers only when the client accepts both content types; a bare
# JSON accept header gets a 406 before auth is even reached, which would make an
# auth assertion pass for the wrong reason.
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _service() -> ConnectService:
    environment = make_environment("local")
    return ConnectService(
        registry=EnvironmentRegistry((environment,)),
        provider=OpenHandsAdapter(lambda _env: "unused"),
        policy=PolicyEngine(),
        audit=RecordingAudit(),
    )


def _app(*, token: str | None = TOKEN, **settings: Any):
    http = HttpSettings(**settings)
    auth, verifier = resolve_auth(http, token)
    server = build_server(_service(), auth=auth, token_verifier=verifier)
    return build_http_app(server, http)


def _client(app: Any, host: str = "127.0.0.1") -> TestClient:
    # The default TestClient host is ``testserver``, which DNS-rebinding
    # protection correctly refuses. A real client sends the host it dialled.
    return TestClient(app, base_url=f"http://{host}:8765")


def _initialize(client: TestClient, headers: dict[str, str] | None = None) -> Any:
    return client.post("/mcp", json=INITIALIZE_BODY, headers={**MCP_HEADERS, **(headers or {})})


# --- Bearer enforcement ------------------------------------------------------


def test_initialize_without_token_is_rejected() -> None:
    with _client(_app()) as client:
        assert _initialize(client).status_code == 401


def test_initialize_with_wrong_token_is_rejected() -> None:
    with _client(_app()) as client:
        assert _initialize(client, {"Authorization": "Bearer wrong"}).status_code == 401


def test_initialize_with_right_token_is_accepted() -> None:
    with _client(_app()) as client:
        response = _initialize(client, {"Authorization": f"Bearer {TOKEN}"})
        assert response.status_code == 200, response.text
        assert "result" in response.text


def test_health_is_reachable_without_a_token() -> None:
    """A load balancer cannot present a credential, so health must not need one."""
    with _client(_app()) as client:
        response = client.get("/healthz")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["auth"] == "bearer"


def test_health_discloses_no_configuration() -> None:
    """Health answers a probe, not a stranger: no environment ids, no versions."""
    with _client(_app()) as client:
        body = client.get("/healthz").json()
        assert "local" not in json.dumps(body)
        assert "environments" not in body
        assert "credential" not in json.dumps(body)


# --- Fail-closed startup -----------------------------------------------------


def test_routable_bind_without_token_refuses_to_start() -> None:
    with pytest.raises(ConfigurationError, match="without a bearer token"):
        # 0.0.0.0 is the exact misconfiguration this must refuse.
        resolve_auth(HttpSettings(host="0.0.0.0"), None)  # noqa: S104


def test_loopback_bind_may_run_without_a_token() -> None:
    auth, verifier = resolve_auth(HttpSettings(host="127.0.0.1"), None)
    assert auth is None and verifier is None


def test_named_token_required_even_on_loopback() -> None:
    """Declaring auth_token_env_var means auth is expected, not optional."""
    settings = HttpSettings(host="127.0.0.1", auth_token_env_var="SOME_VAR")
    with pytest.raises(ConfigurationError, match="without a bearer token"):
        resolve_auth(settings, None)


def test_build_http_app_rejects_a_server_without_auth_on_routable_host() -> None:
    """The check is repeated at app build time so no caller can bypass it."""
    server = build_server(_service())
    with pytest.raises(ConfigurationError, match="without a bearer token"):
        build_http_app(server, HttpSettings(host="0.0.0.0"))  # noqa: S104


# --- Token and settings validation ------------------------------------------


def test_short_token_is_rejected() -> None:
    with pytest.raises(ConfigurationError, match="too short"):
        StaticTokenVerifier("x" * (MIN_BEARER_TOKEN_LENGTH - 1))


@pytest.mark.asyncio
async def test_verifier_accepts_only_the_exact_token() -> None:
    verifier = StaticTokenVerifier(TOKEN)
    assert await verifier.verify_token(TOKEN) is not None
    assert await verifier.verify_token(TOKEN + "x") is None
    assert await verifier.verify_token("") is None


def test_public_http_url_is_rejected_for_a_remote_host() -> None:
    with pytest.raises(ValueError, match="https"):
        HttpSettings(public_base_url="http://example.com")


def test_public_http_url_is_allowed_on_loopback() -> None:
    assert HttpSettings(public_base_url="http://127.0.0.1:8765").public_base_url


def test_empty_token_env_var_name_is_rejected() -> None:
    with pytest.raises(ValueError):
        HttpSettings(auth_token_env_var="   ")


# --- DNS rebinding protection ------------------------------------------------


def test_foreign_host_header_is_rejected() -> None:
    """A hostile origin that re-resolves a name to this server must not drive it."""
    with _client(_app()) as client:
        response = _initialize(
            client,
            {"Authorization": f"Bearer {TOKEN}", "Host": "attacker.example"},
        )
        assert response.status_code in {400, 401, 403, 421}


def test_configured_public_host_is_accepted() -> None:
    app = _app(public_base_url="https://bridge.example.com", port=8765)
    with _client(app) as client:
        response = _initialize(
            client,
            {"Authorization": f"Bearer {TOKEN}", "Host": "bridge.example.com"},
        )
        assert response.status_code == 200, response.text


def test_foreign_origin_header_is_rejected() -> None:
    """A browser on another origin must not be able to drive this server.

    DNS-rebinding protection covers the ``Host`` header; without an ``Origin``
    check a page on ``evil.example`` that can reach the port could still POST a
    browser request here. A present-but-foreign ``Origin`` must be refused, and
    a same-origin one accepted, so the control is shown to discriminate rather
    than reject everything.
    """
    with _client(_app()) as client:
        foreign = _initialize(
            client,
            {"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example"},
        )
        assert foreign.status_code == 403, foreign.text

        same = _initialize(
            client,
            {"Authorization": f"Bearer {TOKEN}", "Origin": "http://127.0.0.1:8765"},
        )
        assert same.status_code == 200, same.text


def test_absent_origin_header_is_accepted() -> None:
    """Non-browser clients (CLI, IDE, MCP SDK) send no Origin and must work."""
    with _client(_app()) as client:
        assert _initialize(client, {"Authorization": f"Bearer {TOKEN}"}).status_code == 200


# --- Rate limiting -----------------------------------------------------------


def test_rate_limiter_allows_up_to_the_limit_then_refuses() -> None:
    limiter = RateLimiter(limit_per_minute=3)
    assert [limiter.allow("client", now=0.0) for _ in range(3)] == [True, True, True]
    assert limiter.allow("client", now=0.0) is False
    # A new window resets the count.
    assert limiter.allow("client", now=61.0) is True


def test_rate_limiter_is_per_client() -> None:
    limiter = RateLimiter(limit_per_minute=1)
    assert limiter.allow("a", now=0.0) is True
    assert limiter.allow("b", now=0.0) is True
    assert limiter.allow("a", now=0.0) is False


def test_rate_limiter_disabled_when_zero() -> None:
    limiter = RateLimiter(limit_per_minute=0)
    assert all(limiter.allow("c", now=0.0) for _ in range(1000))


# --- Forwarded-header trust --------------------------------------------------


def test_forwarded_trust_is_off_by_default() -> None:
    """Trusting X-Forwarded-* by default lets a direct client spoof its address."""
    assert HttpSettings().trust_forwarded_proto is False


def test_forwarded_trust_without_named_proxies_is_rejected() -> None:
    """Enabling forwarded trust without naming a proxy fails closed at load time."""
    with pytest.raises(ValueError, match="trusted_proxy_ips"):
        HttpSettings(trust_forwarded_proto=True)


def test_forwarded_trust_with_named_proxies_is_accepted() -> None:
    settings = HttpSettings(trust_forwarded_proto=True, trusted_proxy_ips=["10.0.0.5"])
    assert settings.trusted_proxy_ips == ["10.0.0.5"]


def test_run_http_never_trusts_the_direct_peer_for_forwarded_headers(monkeypatch: Any) -> None:
    """The uvicorn config must not leave ``forwarded_allow_ips`` at its spoofable default.

    ``uvicorn`` treats ``forwarded_allow_ips=None`` (or the unset default) as
    "trust the direct peer". A client that can reach the port then rotates
    ``X-Forwarded-For`` and evades the per-client rate limiter, because the
    limiter keys on that header once proxy handling is on. This asserts the
    constructed config trusts only the explicitly named proxy — and nobody at
    all when forwarded trust is off.
    """
    import uvicorn

    from openhands_connect.remote import run_http

    # Each run records under its own key: reusing one dict entry would let mypy
    # narrow the first ``is False`` assert into the second block and report it
    # unreachable.
    captured: dict[str, Any] = {}
    label = {"name": "off"}

    class _Recorder:
        def __init__(self, config: Any) -> None:
            captured[label["name"]] = config

        def run(self) -> None:
            return None

    monkeypatch.setattr(uvicorn, "Server", _Recorder)

    server = build_server(_service())

    run_http(server, HttpSettings(host="127.0.0.1", port=8765))
    label["name"] = "on"
    run_http(
        server,
        HttpSettings(
            host="127.0.0.1",
            port=8765,
            trust_forwarded_proto=True,
            trusted_proxy_ips=["10.0.0.5", "10.0.0.6"],
        ),
    )

    off = captured["off"]
    assert off.proxy_headers is False
    # "" means "trust no peer"; None would mean "trust the direct peer".
    assert off.forwarded_allow_ips == ""

    on = captured["on"]
    assert on.proxy_headers is True
    assert on.forwarded_allow_ips == "10.0.0.5,10.0.0.6"


@pytest.mark.asyncio
async def test_spoofed_forwarded_for_cannot_evade_the_rate_limiter() -> None:
    """End-to-end: a rotating ``X-Forwarded-For`` must not reset the client's budget.

    This serves the app with the *production* uvicorn config
    (``build_uvicorn_config``) on a real socket. Before the fix, forwarded
    headers were trusted from loopback by default, so a client reaching the port
    sent a different ``X-Forwarded-For`` per request, the limiter keyed on each
    spoofed value, and a 2/min budget never reached 429. After the fix the direct
    peer's forwarded header is ignored, so the third request is refused
    regardless of what it claims about its address.
    """
    import httpx2
    import uvicorn

    from openhands_connect.remote import build_uvicorn_config

    settings = HttpSettings(host="127.0.0.1", port=_free_port(), rate_limit_per_minute=2)
    auth, verifier = resolve_auth(settings, TOKEN)
    server = build_server(_service(), auth=auth, token_verifier=verifier)
    app = build_http_app(server, settings)

    uvicorn_server = uvicorn.Server(build_uvicorn_config(app, settings, log_level="error"))
    serve = asyncio.create_task(uvicorn_server.serve())
    url = f"http://{settings.host}:{settings.port}{settings.mcp_path}"
    try:
        await _await_port(uvicorn_server, settings)
        async with httpx2.AsyncClient(timeout=5.0) as client:
            codes = []
            for i in range(5):
                response = await client.get(
                    url, headers={**MCP_HEADERS, "X-Forwarded-For": f"10.0.0.{i}"}
                )
                codes.append(response.status_code)
    finally:
        uvicorn_server.should_exit = True
        await serve

    assert codes[:2] == [401, 401], codes
    assert 429 in codes, f"rate limiter evaded by spoofed X-Forwarded-For: {codes}"


def _free_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _await_port(server: Any, settings: HttpSettings, attempts: int = 100) -> None:
    for _ in range(attempts):
        if server.started:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"server never started on {settings.host}:{settings.port}")


# --- Config integration ------------------------------------------------------


def _write_config(tmp_path: Any, server_section: str) -> Any:
    path = tmp_path / "environments.yaml"
    path.write_text(VALID_CONFIG + server_section, encoding="utf-8")
    return path


def test_server_section_is_loaded(tmp_path: Any) -> None:
    path = _write_config(
        tmp_path,
        "server:\n  host: 127.0.0.1\n  port: 9999\n  auth_token_env_var: MY_TOKEN\n",
    )
    config = load_config(path, env={"OH_TEST_API_KEY": "k"})
    assert config.http is not None
    assert config.http.port == 9999
    assert config.http.auth_token_env_var == "MY_TOKEN"


def test_absent_server_section_yields_no_http_settings(tmp_path: Any) -> None:
    path = _write_config(tmp_path, "")
    config = load_config(path, env={"OH_TEST_API_KEY": "k"})
    assert config.http is None


def test_absent_server_section_does_not_import_the_http_stack(tmp_path: Any) -> None:
    """A stdio-only deployment must not load Starlette/uvicorn just to read config.

    Checked in a subprocess so an earlier import in this test session cannot
    make it pass vacuously.
    """
    path = _write_config(tmp_path, "")
    script = (
        "import sys, openhands_connect.config as c;"
        f"cfg = c.load_config({str(path)!r}, env={{'OH_TEST_API_KEY': 'k'}});"
        "assert cfg.http is None;"
        "print('starlette' in sys.modules, 'uvicorn' in sys.modules)"
    )
    # Every component is generated by this test: the interpreter running the
    # suite and a pytest tmp_path. Nothing comes from outside the process.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False", result.stdout


def test_cli_port_override_is_validated(tmp_path: Any) -> None:
    """A bad ``--port`` must be a config error, not an ``OverflowError`` at bind.

    The override path rebuilds ``HttpSettings`` with ``model_copy``, which skips
    field validation, so this range is checked explicitly in ``_http_settings``.
    Without that check the process dies inside asyncio with a traceback that
    tells the operator nothing about the flag they passed.
    """
    from openhands_connect.mcp_server.__main__ import _http_settings

    path = _write_config(tmp_path, "server:\n  host: 127.0.0.1\n  port: 9999\n")
    config = load_config(path, env={"OH_TEST_API_KEY": "k"})

    with pytest.raises(ConfigurationError, match="--port"):
        _http_settings(config, host=None, port=99999)
    with pytest.raises(ConfigurationError, match="--port"):
        _http_settings(config, host=None, port=0)


def test_http_port_env_var_is_honoured(tmp_path: Any, monkeypatch: Any) -> None:
    """``OH_CONNECT_HTTP_PORT`` must reach the listener, not just the healthcheck.

    The Dockerfile and compose healthcheck both probe ``$OH_CONNECT_HTTP_PORT``.
    While the application ignored it, a container started with a different port
    bound one port and had its healthcheck probe another, so it reported
    unhealthy while serving perfectly — a deployment bug the unit gate missed
    because nothing exercised the variable.
    """
    from openhands_connect.mcp_server.__main__ import _http_settings

    path = _write_config(tmp_path, "server:\n  host: 127.0.0.1\n  port: 9999\n")
    config = load_config(path, env={"OH_TEST_API_KEY": "k"})

    monkeypatch.setenv("OH_CONNECT_HTTP_PORT", "8080")
    assert _http_settings(config, host=None, port=None).port == 8080
    # An explicit flag is more specific than the environment, so it wins.
    assert _http_settings(config, host=None, port=7777).port == 7777

    monkeypatch.delenv("OH_CONNECT_HTTP_PORT")
    assert _http_settings(config, host=None, port=None).port == 9999

    monkeypatch.setenv("OH_CONNECT_HTTP_PORT", "not-a-port")
    with pytest.raises(ConfigurationError, match="OH_CONNECT_HTTP_PORT"):
        _http_settings(config, host=None, port=None)

    monkeypatch.setenv("OH_CONNECT_HTTP_PORT", "70000")
    with pytest.raises(ConfigurationError, match="OH_CONNECT_HTTP_PORT"):
        _http_settings(config, host=None, port=None)


def test_cli_host_override_still_requires_a_token(tmp_path: Any) -> None:
    """Rebinding from loopback to routable via ``--host`` must not skip the token check.

    ``_http_settings`` uses ``model_copy``, which also skips the validators, so
    the fail-closed rule has to be enforced on the resulting object rather than
    trusted to have run already.
    """
    from openhands_connect.mcp_server.__main__ import _http_settings, _resolve_http_token

    path = _write_config(tmp_path, "server:\n  host: 127.0.0.1\n  port: 9999\n")
    config = load_config(path, env={"OH_TEST_API_KEY": "k"})

    # Binding every interface is the situation under test, not a deployment choice.
    settings = _http_settings(config, host="0.0.0.0", port=None)  # noqa: S104
    assert settings.requires_auth()
    with pytest.raises(ConfigurationError, match="bearer token"):
        _resolve_http_token(settings)


def test_invalid_server_section_fails_at_load_time(tmp_path: Any) -> None:
    """A bad port must be reported at startup, not when the first request lands."""
    path = _write_config(tmp_path, "server:\n  port: 70000\n")
    with pytest.raises(ConfigurationError, match="server"):
        load_config(path, env={"OH_TEST_API_KEY": "k"})


def test_unknown_server_key_is_rejected(tmp_path: Any) -> None:
    path = _write_config(tmp_path, "server:\n  publc_base_url: https://x.example\n")
    with pytest.raises(ConfigurationError, match="server"):
        load_config(path, env={"OH_TEST_API_KEY": "k"})


def test_forwarded_trust_setting_survives_the_config_load_path(tmp_path: Any) -> None:
    """The operator reaches this control through YAML, so test that path, not the model alone.

    A model-level test would still pass if the loader dropped or renamed the
    fields. This asserts the three outcomes an operator can hit: trust-on
    without proxies is refused, trust-on with a proxy is accepted and carried
    through, and the unset default is off.
    """
    bad = _write_config(tmp_path, "server:\n  host: 127.0.0.1\n  trust_forwarded_proto: true\n")
    with pytest.raises(ConfigurationError, match="trusted_proxy_ips"):
        load_config(bad, env={"OH_TEST_API_KEY": "k"})

    good = _write_config(
        tmp_path,
        (
            "server:\n  host: 127.0.0.1\n  trust_forwarded_proto: true\n"
            "  trusted_proxy_ips: ['10.0.0.5']\n"
        ),
    )
    loaded = load_config(good, env={"OH_TEST_API_KEY": "k"})
    assert loaded.http is not None
    assert loaded.http.trust_forwarded_proto is True
    assert loaded.http.trusted_proxy_ips == ["10.0.0.5"]

    default = load_config(
        _write_config(tmp_path, "server:\n  host: 127.0.0.1\n"), env={"OH_TEST_API_KEY": "k"}
    )
    assert default.http is not None
    assert default.http.trust_forwarded_proto is False

"""Entry point for the OpenHands Connect MCP server.

Configuration comes from ``OH_CONNECT_CONFIG`` (or ``config/environments.yaml``).
Audit events go to stderr by default, or to ``OH_CONNECT_AUDIT_LOG`` when set.
Credentials are read from the environment variable each environment names; no
credential is ever accepted on the command line or from the config file.

Transport is chosen explicitly and never switches on its own:

* ``--transport stdio`` (the default) speaks MCP over stdin/stdout, which is
  what a local client such as Claude Desktop or an IDE launches.
* ``--transport http`` serves Streamable HTTP for a remote client such as
  ChatGPT, and requires a bearer token unless the bind address is loopback.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

from openhands_connect.adapters.openhands import OpenHandsAdapter
from openhands_connect.audit import FileAuditSink, StreamAuditSink
from openhands_connect.config import LoadedConfig, load_config
from openhands_connect.domain.errors import ConfigurationError
from openhands_connect.domain.registry import EnvironmentRegistry
from openhands_connect.mcp_server.server import build_server
from openhands_connect.policy import PolicyEngine
from openhands_connect.redaction import Redactor
from openhands_connect.remote import (
    HttpSettings,
    build_oauth_provider,
    resolve_auth,
    run_http,
)
from openhands_connect.service import ConnectService

AUDIT_LOG_ENV_VAR = "OH_CONNECT_AUDIT_LOG"
HTTP_PORT_ENV_VAR = "OH_CONNECT_HTTP_PORT"

TRANSPORTS = ("stdio", "http")


def build_service() -> ConnectService:
    return _service_from_config(load_config())


def build_service_with_config() -> tuple[ConnectService, LoadedConfig]:
    """Build the service *and* return the config.

    The HTTP transport needs the ``server:`` section, which lives in the config;
    stdio does not. Keeping ``build_service`` unchanged means existing callers
    (and tests) keep the same contract.
    """
    config = load_config()
    return _service_from_config(config), config


def _service_from_config(config: LoadedConfig) -> ConnectService:
    redactor = Redactor(_known_credentials(config))
    provider = OpenHandsAdapter(
        lambda environment: config.credential_for(environment), redactor=redactor
    )
    audit_path = os.environ.get(AUDIT_LOG_ENV_VAR)
    audit = FileAuditSink(audit_path) if audit_path else StreamAuditSink()
    return ConnectService(
        registry=EnvironmentRegistry(config.environments),
        provider=provider,
        policy=PolicyEngine(),
        audit=audit,
    )


def _known_credentials(config: LoadedConfig) -> tuple[str, ...]:
    """Credentials available now, for the redactor's literal set.

    Best effort: a credential that is configured but absent must not stop the
    server from starting, because listing environments has to keep working.
    The adapter resolves credentials strictly at call time and fails closed
    there, so an operation on an unconfigured environment cannot proceed.
    """
    values: list[str] = []
    for environment in config.environments:
        try:
            value = config.credential_for(environment)
        except ConfigurationError:
            continue
        if value:
            values.append(value)
    return tuple(values)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="openhands-connect",
        description="MCP bridge to explicitly configured OpenHands execution environments.",
    )
    parser.add_argument(
        "--transport",
        choices=TRANSPORTS,
        default="stdio",
        help="MCP transport to serve (default: stdio). Chosen explicitly; never inferred.",
    )
    parser.add_argument(
        "--host",
        default=None,
        help="HTTP bind address (http transport only). Overrides the config 'server.host'.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="HTTP port (http transport only). Overrides the config 'server.port'.",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=("critical", "error", "warning", "info", "debug", "trace"),
        help="HTTP server log level (http transport only).",
    )
    return parser.parse_args(argv)


def _http_port_from_env() -> int | None:
    """The port from ``OH_CONNECT_HTTP_PORT``, if set.

    Container deployments advertise this variable (the Dockerfile ENV and the
    healthcheck both use it), so the application has to honour it or the
    healthcheck probes a port nothing is listening on. Precedence is
    ``--port`` > this variable > the config file, because the most specific
    override should win in the order an operator would expect.
    """
    raw = os.environ.get(HTTP_PORT_ENV_VAR)
    if raw is None or not raw.strip():
        return None
    try:
        port = int(raw)
    except ValueError:
        raise ConfigurationError(
            f"{HTTP_PORT_ENV_VAR} must be an integer port, got {raw!r}"
        ) from None
    if not 1 <= port <= 65535:
        raise ConfigurationError(f"{HTTP_PORT_ENV_VAR} must be between 1 and 65535, got {port}")
    return port


def _http_settings(config: LoadedConfig, *, host: str | None, port: int | None) -> HttpSettings:
    """Combine the config section with environment and command-line overrides.

    Command-line values win so an operator can rebind a container without
    editing a baked-in config file, and ``OH_CONNECT_HTTP_PORT`` sits between
    the flag and the config file so a container image can carry its port as
    configuration. ``model_copy`` skips field validation, so the overrides are
    range-checked here rather than trusted: a bad ``--port`` would otherwise
    surface as an ``OverflowError`` from inside asyncio at bind time, naming
    neither the flag nor the config.
    """
    if port is not None and not 1 <= port <= 65535:
        raise ConfigurationError(f"--port must be between 1 and 65535, got {port}")
    base = config.http or HttpSettings()
    updates: dict[str, object] = {}
    if host is not None:
        updates["host"] = host
    resolved_port = port if port is not None else _http_port_from_env()
    if resolved_port is not None:
        updates["port"] = resolved_port
    return base.model_copy(update=updates) if updates else base


def _resolve_http_token(settings: HttpSettings) -> str | None:
    """Read the bearer token — or, in OAuth mode, the pairing code — from its env var.

    An unset variable on a listener that requires auth is a startup error, not
    a request-time surprise: a gateway that begins accepting anonymous task
    creation because a variable was not exported is exactly the failure this
    check prevents.

    In OAuth mode the same resolution applies to the operator pairing code: it
    is the secret that gates consent, so a missing one must stop the process
    rather than yield an authorization server anyone can approve themselves on.
    """
    env_var = (
        settings.oauth_pairing_code_env_var
        if settings.oauth_enabled
        else settings.auth_token_env_var
    )
    if env_var is None:
        if settings.requires_auth():
            raise ConfigurationError(
                f"http transport bound to {settings.host!r} requires a bearer token: "
                "set 'server.auth_token_env_var' in the config and export that variable, "
                "or bind to a loopback address such as 127.0.0.1"
            )
        return None
    token = os.environ.get(env_var)
    if not token:
        raise ConfigurationError(f"http transport requires {env_var}, which is not set")
    return token


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    try:
        service, config = build_service_with_config()

        if args.transport == "http":
            settings = _http_settings(config, host=args.host, port=args.port)
            token = _resolve_http_token(settings)
            if settings.oauth_enabled:
                provider = build_oauth_provider(settings, token)
                auth, verifier = resolve_auth(settings, token)
                server = build_server(
                    service,
                    auth=auth,
                    token_verifier=verifier,
                    auth_server_provider=provider,
                )
                run_http(server, settings, log_level=args.log_level, oauth_provider=provider)
            else:
                auth, verifier = resolve_auth(settings, token)
                server = build_server(service, auth=auth, token_verifier=verifier)
                run_http(server, settings, log_level=args.log_level)
            return

        build_server(service).run()
    except ConfigurationError as exc:
        logging.basicConfig(level=logging.ERROR, stream=sys.stderr)
        logging.getLogger(__name__).error("openhands-connect: %s", exc)
        raise SystemExit(2) from exc


if __name__ == "__main__":
    main()

"""End-to-end task execution over the remote MCP transport.

This is the Phase 4 item D proof, kept in the repository so it can be re-run
rather than believed: it starts the real Streamable HTTP app on a free loopback
port, connects with the MCP SDK's own client, and drives a full task lifecycle
against a live Agent Server. The agent is asked to create a file, and the file
is read back from disk, so a "completed" status that did not actually do the
work would fail the test.

Opt-in, like the other live tests. Requires:

* ``OH_CONNECT_INTEGRATION_BASE_URL`` — the Agent Server URL
* ``OH_CONNECT_INTEGRATION_API_KEY`` — its session API key (optional; an
  anonymous loopback server needs none)
* ``OH_CONNECT_INTEGRATION_WORKSPACE`` — a writable directory for the agent
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import socket
from typing import Any

import httpx2
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from openhands_connect.adapters.openhands import OpenHandsAdapter
from openhands_connect.domain.models import EXECUTION_OPERATIONS, READ_OPERATIONS
from openhands_connect.domain.registry import EnvironmentRegistry
from openhands_connect.mcp_server.server import build_server
from openhands_connect.policy import PolicyEngine
from openhands_connect.remote import HttpSettings, build_http_app, resolve_auth
from openhands_connect.service import ConnectService
from openhands_connect.tests.conftest import RecordingAudit, make_environment

pytestmark = pytest.mark.integration

BASE_URL = os.environ.get("OH_CONNECT_INTEGRATION_BASE_URL")
API_KEY = os.environ.get("OH_CONNECT_INTEGRATION_API_KEY")
WORKSPACE = os.environ.get("OH_CONNECT_INTEGRATION_WORKSPACE")
AGENT_PROFILE = os.environ.get("OH_CONNECT_INTEGRATION_AGENT_PROFILE", "autonomous")
TOKEN = "integration-token-value-long-enough"

requires_server = pytest.mark.skipif(
    not BASE_URL, reason="OH_CONNECT_INTEGRATION_BASE_URL is not set"
)

TERMINAL = {"completed", "failed", "cancelled"}


def payload(result: Any) -> dict[str, Any]:
    return json.loads(result.content[0].text)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_app() -> Any:
    environment = make_environment(
        "live",
        base_url=BASE_URL,
        request_timeout_seconds=120,
        default_agent_profile_id=AGENT_PROFILE,
        credential_env_var="OH_CONNECT_INTEGRATION_API_KEY" if API_KEY else None,
        allowed=frozenset(READ_OPERATIONS | EXECUTION_OPERATIONS),
    )
    service = ConnectService(
        registry=EnvironmentRegistry((environment,)),
        provider=OpenHandsAdapter(lambda _env: API_KEY),
        policy=PolicyEngine(),
        audit=RecordingAudit(),
    )
    settings = HttpSettings(host="127.0.0.1", port=free_port())
    auth, verifier = resolve_auth(settings, TOKEN)
    server = build_server(service, auth=auth, token_verifier=verifier)
    return build_http_app(server, settings), settings


async def with_server(call: Any) -> Any:
    """Run the app on a real socket for the duration of ``call(url)``."""
    app, settings = build_app()
    config = uvicorn.Config(app, host=settings.host, port=settings.port, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    try:
        return await call(f"http://{settings.host}:{settings.port}{settings.mcp_path}")
    finally:
        server.should_exit = True
        await task


@requires_server
@pytest.mark.asyncio
async def test_task_lifecycle_over_streamable_http() -> None:
    proof = pathlib.Path(WORKSPACE or ".") / "remote-e2e.txt"
    # Remove any earlier artifact first: a file left by a previous run would
    # make the final assertion pass even if this run's agent did nothing.
    proof.unlink(missing_ok=True)

    async def run(url: str) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {TOKEN}"}
        timeout = httpx2.Timeout(30.0, read=180.0)
        async with (
            httpx2.AsyncClient(headers=headers, timeout=timeout) as http_client,
            streamable_http_client(url, http_client=http_client) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            health = payload(
                await session.call_tool("check_environment", {"environment_id": "live"})
            )
            assert health["reachable"] is True, health
            assert health["credential_state"] == "accepted", health

            created = payload(
                await session.call_tool(
                    "create_task",
                    {
                        "environment_id": "live",
                        "prompt": (
                            "Create a file named remote-e2e.txt in the current working "
                            "directory containing exactly the line remote-mcp-e2e. "
                            "Then reply DONE. Do not do anything else."
                        ),
                        "workspace": WORKSPACE,
                    },
                )
            )
            task_id = created["task_id"]

            final: dict[str, Any] = {}
            for _ in range(120):
                await asyncio.sleep(2)
                final = payload(
                    await session.call_tool(
                        "get_task", {"environment_id": "live", "task_id": task_id}
                    )
                )
                if final["state"] in TERMINAL:
                    break
            return final

    final = await with_server(run)
    assert final["state"] == "completed", final

    if WORKSPACE:
        assert proof.exists(), f"agent reported completed but {proof} is missing"
        assert proof.read_text().strip() == "remote-mcp-e2e"

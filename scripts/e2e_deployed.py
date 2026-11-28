"""Drive an already-deployed OpenHands Connect over Streamable HTTP.

This is the "deployment validation" client: unlike ``test_remote_e2e.py``, it
does not build the app in-process — it connects to a URL a real deployment is
already serving (container, VM, tunnel) and runs the full mission workflow.
That distinction matters, because an in-process uvicorn server proves the code
works while a container in front of a network proves the *deployment* works.

Usage::

    OH_CONNECT_E2E_URL=http://127.0.0.1:8790/mcp \
    OH_CONNECT_E2E_TOKEN=<bearer> \
    OH_CONNECT_E2E_ENVIRONMENT=live \
    OH_CONNECT_E2E_WORKSPACE=/tmp/agent-work \
    uv run python scripts/e2e_deployed.py

Read-only by design: it asks the agent to inspect a repository and report, and
never asks it to modify, commit, or deploy anything.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

URL = os.environ.get("OH_CONNECT_E2E_URL", "http://127.0.0.1:8790/mcp")
TOKEN = os.environ.get("OH_CONNECT_E2E_TOKEN", "")
ENVIRONMENT = os.environ.get("OH_CONNECT_E2E_ENVIRONMENT", "")
WORKSPACE = os.environ.get("OH_CONNECT_E2E_WORKSPACE")
TIMEOUT_SECONDS = float(os.environ.get("OH_CONNECT_E2E_TIMEOUT", "600"))

TERMINAL = {"completed", "failed", "cancelled"}


def payload(result: Any) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads(result.content[0].text)
    return parsed


def fail(message: str) -> None:
    print(f"FAIL: {message}")
    sys.exit(1)


def verified(label: str, value: Any) -> None:
    print(f"  [verified] {label}: {value}")


async def main() -> None:
    if not TOKEN:
        fail("OH_CONNECT_E2E_TOKEN is not set")
    if not ENVIRONMENT:
        fail("OH_CONNECT_E2E_ENVIRONMENT is not set (refusing to guess an environment)")

    headers = {"Authorization": f"Bearer {TOKEN}"}
    # A task that runs an agent takes minutes; the read timeout must outlast it.
    timeout = httpx2.Timeout(30.0, read=180.0)
    started = time.monotonic()

    async with (
        httpx2.AsyncClient(headers=headers, timeout=timeout) as http_client,
        streamable_http_client(URL, http_client=http_client) as (read, write),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        info = init.server_info
        verified(
            "MCP initialized",
            f"{info.name} {info.version} (protocol {init.protocol_version})",
        )

        tools = await session.list_tools()
        names = sorted(tool.name for tool in tools.tools)
        verified("tool discovery", f"{len(names)} tools: {', '.join(names)}")

        envs = payload(await session.call_tool("list_environments", {}))
        listed = [item["id"] for item in envs["environments"]]
        verified("list_environments", listed)
        if ENVIRONMENT not in listed:
            fail(f"environment {ENVIRONMENT!r} not in {listed}")

        health = payload(
            await session.call_tool("check_environment", {"environment_id": ENVIRONMENT})
        )
        verified(
            "check_environment",
            f"reachable={health['reachable']} credential_state={health['credential_state']}",
        )
        if not health["reachable"]:
            fail(f"environment not reachable: {health}")

        prompt = (
            "Using only read-only shell commands, inspect the OpenHands Connect "
            "repository in this workspace and report: (1) the current git branch, "
            "(2) the latest commit hash and subject, (3) whether the working tree "
            "is clean, and (4) the three highest-priority unfinished Phase 4 tasks "
            "from docs/ROADMAP.md. Do NOT modify, create, delete, commit, or deploy "
            "anything. Reply with a short factual report and label anything you "
            "could not determine as an assumption."
        )
        created = payload(
            await session.call_tool(
                "create_task",
                {
                    "environment_id": ENVIRONMENT,
                    "prompt": prompt,
                    **({"workspace": WORKSPACE} if WORKSPACE else {}),
                },
            )
        )
        if "task_id" not in created:
            fail(f"create_task failed: {json.dumps(created, indent=2)}")
        task_id = created["task_id"]
        verified("create_task", task_id)

        final: dict[str, Any] = {}
        deadline = time.monotonic() + TIMEOUT_SECONDS
        seen: list[str] = []
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            final = payload(
                await session.call_tool(
                    "get_task", {"environment_id": ENVIRONMENT, "task_id": task_id}
                )
            )
            state = str(final.get("state"))
            if not seen or seen[-1] != state:
                seen.append(state)
                print(f"  [state] {state}")
            if state in TERMINAL:
                break
        verified("lifecycle states observed", " -> ".join(seen))
        if final.get("state") != "completed":
            fail(f"task did not complete: {final.get('state')} ({final.get('error')})")

        logs = payload(
            await session.call_tool(
                "get_task_logs", {"environment_id": ENVIRONMENT, "task_id": task_id}
            )
        )
        entries = logs.get("entries") or []
        verified(
            "get_task_logs",
            f"{len(entries)} entries, truncated={logs.get('truncated')}, "
            f"has_more={logs.get('has_more')}",
        )

        result = payload(
            await session.call_tool(
                "get_task_result", {"environment_id": ENVIRONMENT, "task_id": task_id}
            )
        )
        available = result.get("available")
        text = result.get("summary") or result.get("detail") or json.dumps(result)
        verified("get_task_result", f"available={available}, {len(str(text))} chars")
        print("\n--- agent report (verbatim) ---")
        print(str(text).strip()[:4000])
        print("--- end report ---\n")

        elapsed = time.monotonic() - started
        print(f"E2E PASS in {elapsed:.1f}s against {URL}")


if __name__ == "__main__":
    asyncio.run(main())

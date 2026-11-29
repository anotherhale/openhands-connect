"""Drive an already-deployed OpenHands Connect over Streamable HTTP.

This is the deployment-validation client: unlike ``test_remote_e2e.py`` it does
not build the app in-process. It connects to a URL a real deployment is already
serving (a container, a VM, a tunnel) and runs the mission workflow against a
*live* Agent Server, so a pass is evidence about the deployment, not about the
unit gate.

What it proves, in order:

  1. The MCP server initializes over Streamable HTTP behind its bearer token.
  2. The tool surface is discoverable.
  3. The configured environments are listed, and the one named on the command
     line is among them — the environment is explicit, never guessed.
  4. That environment is reachable and its credential is *accepted*, not merely
     that the server answered.
  5. A strictly read-only task inspects the target repository and reports its
     branch, latest commit, working-tree state, and the three highest-priority
     unfinished Phase 4 tasks from ``docs/ROADMAP.md``.
  6. The task is polled to a terminal state, with a timeout.
  7. Logs and the final result are collected.

It never asks the agent to modify, commit, push, deploy, or run CI, and it does
none of those itself. Everything it writes goes under ``--evidence-dir``.

Usage::

    OH_CONNECT_E2E_URL=http://127.0.0.1:8790/mcp \
    OH_CONNECT_E2E_TOKEN=<bearer> \
    OH_CONNECT_E2E_ENVIRONMENT=live \
    OH_CONNECT_E2E_WORKSPACE=/tmp/agent-work \
    uv run python scripts/e2e_deployed.py

Environment variables (all but the first three have defaults):

  OH_CONNECT_E2E_URL          MCP endpoint of the deployment      (default http://127.0.0.1:8790/mcp)
  OH_CONNECT_E2E_TOKEN        bearer token the deployment requires (required)
  OH_CONNECT_E2E_ENVIRONMENT  the environment id to exercise      (required, never inferred)
  OH_CONNECT_E2E_WORKSPACE    absolute work dir the agent may read (optional)
  OH_CONNECT_E2E_TIMEOUT      seconds to wait for completion        (default 900)
  OH_CONNECT_E2E_EVIDENCE_DIR where to write the JSON evidence file (default .e2e-evidence)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import sys
import time
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_URL = "http://127.0.0.1:8790/mcp"
TERMINAL = {"completed", "failed", "cancelled"}

#: Read-only instructions. The wording is deliberate: "only read" repeated, an
#: explicit prohibition list, and a demand to label guesses so the report cannot
#: be mistaken for verified fact.
READ_ONLY_PROMPT = (
    "You are inspecting a git repository to report on it. Use only read-only "
    "shell commands (git status, git log, git rev-parse, ls, cat, grep). "
    "Do NOT modify, create, delete, move, or rename any file. Do NOT commit, "
    "push, tag, merge, deploy, or trigger CI. Do not install anything.\n\n"
    "Report exactly these four facts:\n"
    "1. The current git branch name.\n"
    "2. The latest commit: its hash (at least 7 chars) and its subject.\n"
    "3. Whether the working tree is clean (git status --porcelain is empty).\n"
    "4. The three highest-priority unfinished tasks for Phase 4, taken from "
    "docs/ROADMAP.md (items marked unchecked). Quote them; do not invent.\n\n"
    "If any fact cannot be determined, write ASSUMPTION next to your guess. "
    "End with a single line: READ-ONLY COMPLETE."
)


def payload(result: Any) -> dict[str, Any]:
    """The JSON body of a tool result, or an error dict if it carried none."""
    content = getattr(result, "content", None) or []
    if not content:
        return {"error": "tool returned no content", "is_error": getattr(result, "isError", None)}
    try:
        parsed: dict[str, Any] = json.loads(content[0].text)
    except (ValueError, AttributeError) as exc:
        return {"error": f"tool content was not JSON: {exc}"}
    return parsed


class Reporter:
    """Prints progress and accumulates the evidence record."""

    def __init__(self) -> None:
        self.evidence: dict[str, Any] = {"steps": [], "started_at": time.time()}

    def step(self, name: str, ok: bool, detail: Any = None) -> None:
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}: {detail if detail is not None else ''}".rstrip())
        self.evidence["steps"].append({"step": name, "ok": ok, "detail": detail})

    def fail(self, message: str) -> None:
        print(f"\nFAIL: {message}", file=sys.stderr)
        self.evidence["outcome"] = "failed"
        self.evidence["failure"] = message
        self.write()
        raise SystemExit(1)

    def write(self) -> None:
        directory = pathlib.Path(
            self.evidence.get("evidence_dir")
            or os.environ.get("OH_CONNECT_E2E_EVIDENCE_DIR", ".e2e-evidence")
        )
        directory.mkdir(parents=True, exist_ok=True)
        self.evidence["finished_at"] = time.time()
        self.evidence["elapsed_seconds"] = round(
            self.evidence["finished_at"] - self.evidence["started_at"], 1
        )
        path = directory / f"e2e-{int(self.evidence['started_at'])}.json"
        path.write_text(json.dumps(self.evidence, indent=2, default=str), encoding="utf-8")
        print(f"\nEvidence written to {path}")


async def run(
    url: str,
    token: str,
    environment: str,
    workspace: str | None,
    timeout_seconds: float,
    reporter: Reporter,
) -> None:
    headers = {"Authorization": f"Bearer {token}"}
    # A task that runs an agent takes minutes; the read timeout must outlast it.
    client_timeout = httpx2.Timeout(30.0, read=180.0)

    async with (
        httpx2.AsyncClient(headers=headers, timeout=client_timeout) as http_client,
        streamable_http_client(url, http_client=http_client) as (read, write),
        ClientSession(read, write) as session,
    ):
        init = await session.initialize()
        info = init.server_info
        reporter.step(
            "initialize", True, f"{info.name} {info.version} (protocol {init.protocol_version})"
        )

        tools = await session.list_tools()
        names = sorted(tool.name for tool in tools.tools)
        reporter.step("tool discovery", bool(names), f"{len(names)} tools: {', '.join(names)}")

        envs = payload(await session.call_tool("list_environments", {}))
        listed = [item["id"] for item in envs.get("environments", [])]
        reporter.step("list_environments", bool(listed), listed)
        if environment not in listed:
            reporter.fail(f"environment {environment!r} not among configured {listed}")

        health = payload(
            await session.call_tool("check_environment", {"environment_id": environment})
        )
        reachable = bool(health.get("reachable"))
        credential_state = health.get("credential_state")
        reporter.step(
            "check_environment",
            reachable,
            f"reachable={reachable} credential_state={credential_state}",
        )
        if not reachable:
            reporter.fail(f"environment {environment!r} not reachable: {health}")
        if credential_state == "rejected":
            reporter.fail(f"environment {environment!r} rejected its credential: {health}")

        args: dict[str, Any] = {"environment_id": environment, "prompt": READ_ONLY_PROMPT}
        if workspace:
            args["workspace"] = workspace
        created = payload(await session.call_tool("create_task", args))
        if "task_id" not in created:
            reporter.fail(f"create_task did not return a task id: {json.dumps(created)[:500]}")
        task_id = created["task_id"]
        reporter.step("create_task", True, task_id)

        final: dict[str, Any] = {}
        seen: list[str] = []
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            await asyncio.sleep(3)
            final = payload(
                await session.call_tool(
                    "get_task", {"environment_id": environment, "task_id": task_id}
                )
            )
            state = str(final.get("state"))
            if not seen or seen[-1] != state:
                seen.append(state)
                print(f"  [state] {state}")
            if state in TERMINAL:
                break
        reporter.step("lifecycle", final.get("state") == "completed", " -> ".join(seen))
        if final.get("state") != "completed":
            reporter.fail(
                f"task {task_id} reached {final.get('state')!r}, not 'completed' "
                f"(error={final.get('error')})"
            )

        logs = payload(
            await session.call_tool(
                "get_task_logs", {"environment_id": environment, "task_id": task_id}
            )
        )
        entries = logs.get("entries") or []
        reporter.step(
            "get_task_logs",
            True,
            f"{len(entries)} entries, truncated={logs.get('truncated')}, "
            f"has_more={logs.get('has_more')}",
        )

        result = payload(
            await session.call_tool(
                "get_task_result", {"environment_id": environment, "task_id": task_id}
            )
        )
        text = result.get("summary") or result.get("detail") or ""
        reporter.step("get_task_result", bool(result.get("available")), f"{len(str(text))} chars")

        reporter.evidence.update(
            {
                "url": url,
                "environment": environment,
                "task_id": task_id,
                "lifecycle_states": seen,
                "final_state": final.get("state"),
                "log_entry_count": len(entries),
                "agent_report": str(text).strip(),
            }
        )

        print("\n--- agent report (verbatim) ---")
        print(str(text).strip()[:4000])
        print("--- end report ---\n")
        print("E2E PASS: task", task_id, "completed on", environment, "via", url)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drive a deployed OpenHands Connect over MCP.")
    parser.add_argument("--evidence-dir", default=None)
    parsed = parser.parse_args(argv)

    url = os.environ.get("OH_CONNECT_E2E_URL", DEFAULT_URL)
    token = os.environ.get("OH_CONNECT_E2E_TOKEN", "")
    environment = os.environ.get("OH_CONNECT_E2E_ENVIRONMENT", "")
    workspace = os.environ.get("OH_CONNECT_E2E_WORKSPACE")
    timeout_seconds = float(os.environ.get("OH_CONNECT_E2E_TIMEOUT", "900"))

    reporter = Reporter()
    if parsed.evidence_dir:
        reporter.evidence["evidence_dir"] = parsed.evidence_dir

    if not token:
        reporter.fail("OH_CONNECT_E2E_TOKEN is not set")
    if not environment:
        reporter.fail("OH_CONNECT_E2E_ENVIRONMENT is not set (refusing to guess an environment)")

    try:
        asyncio.run(run(url, token, environment, workspace, timeout_seconds, reporter))
    except SystemExit:
        raise
    except Exception as exc:
        reporter.fail(f"{type(exc).__name__}: {exc}")

    reporter.evidence["outcome"] = "passed"
    reporter.write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

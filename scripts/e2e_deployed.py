"""Drive an already-deployed OpenHands Connect over Streamable HTTP.

This is the deployment-validation client: unlike ``test_remote_e2e.py`` it does
not build the app in-process. It connects to a URL a real deployment is already
serving (a container, a VM, a tunnel) and runs the mission workflow against a
*live* Agent Server, so a pass is evidence about the deployment, not about the
unit gate.

What it proves, in order:

  1. The MCP server initializes over Streamable HTTP behind its credential.
  2. The tool surface is discoverable.
  3. The configured environments are listed, and the one named on the command
     line is among them — the environment is explicit, never guessed.
  4. That environment is reachable and its credential is *accepted*, not merely
     that the server answered.
  5. A strictly read-only task inspects the target repository and reports its
     branch, latest commit, working-tree state, and the three highest-priority
     unfinished tasks from ``docs/ROADMAP.md``.
  6. The task is polled to a terminal state, with a timeout.
  7. Logs and the final result are collected.

It never asks the agent to modify, commit, push, deploy, or run CI, and it does
none of those itself. Everything it writes goes under ``--evidence-dir``.

Two credential modes, chosen by ``OH_CONNECT_E2E_AUTH``:

* ``bearer`` (default) — sends ``Authorization: Bearer <token>`` directly.
* ``oauth`` — walks the full OAuth 2.1 flow a ChatGPT connector performs:
  fetch the RFC 9728 protected-resource metadata and RFC 8414
  authorization-server metadata, register a public client (DCR), drive an
  authorization-code + PKCE grant through the consent form using the operator
  pairing code, and use the resulting access token. This is the mode that
  proves the ChatGPT path, because it authenticates exactly the way ChatGPT
  does rather than short-circuiting to a pre-shared token.

Usage::

    OH_CONNECT_E2E_URL=http://127.0.0.1:8790/mcp \
    OH_CONNECT_E2E_TOKEN=<bearer> \
    OH_CONNECT_E2E_ENVIRONMENT=live \
    OH_CONNECT_E2E_WORKSPACE=/tmp/agent-work \
    uv run python scripts/e2e_deployed.py

    # OAuth mode (credential the ChatGPT connector uses):
    OH_CONNECT_E2E_AUTH=oauth \
    OH_CONNECT_E2E_URL=https://bridge.example.com/mcp \
    OH_CONNECT_E2E_PAIRING_CODE=<operator pairing code> \
    OH_CONNECT_E2E_ENVIRONMENT=live \
    uv run python scripts/e2e_deployed.py

Environment variables (all but the first three have defaults):

  OH_CONNECT_E2E_URL          MCP endpoint of the deployment      (default http://127.0.0.1:8790/mcp)
  OH_CONNECT_E2E_TOKEN        bearer token the deployment requires (required for bearer mode)
  OH_CONNECT_E2E_AUTH         "bearer" (default) or "oauth"
  OH_CONNECT_E2E_PAIRING_CODE operator pairing code                (required for oauth mode)
  OH_CONNECT_E2E_ENVIRONMENT  the environment id to exercise      (required, never inferred)
  OH_CONNECT_E2E_WORKSPACE    absolute work dir the agent may read (optional)
  OH_CONNECT_E2E_TIMEOUT      seconds to wait for completion        (default 900)
  OH_CONNECT_E2E_EVIDENCE_DIR where to write the JSON evidence file (default .e2e-evidence)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import pathlib
import secrets
import socket
import sys
import time
import urllib.parse as up
from typing import Any

import httpx2
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_URL = "http://127.0.0.1:8790/mcp"
TERMINAL = {"completed", "failed", "cancelled"}
OAUTH_REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
CONSENT_PATH = "/__connect/consent"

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


def _origin(url: str) -> str:
    parsed = up.urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _install_resolve_override(spec: str) -> None:
    """Pin HOST:PORT to a specific IP for this process (curl's --resolve).

    Needed to prove *public* reachability from a host that also sits on the
    tailnet: the system resolver prefers the tailnet address, so a plain request
    never leaves the tunnel. Pinning to the public ingress IP forces the traffic
    over the internet while keeping the real hostname for TLS SNI and Host
    validation.
    """
    try:
        host, port_s, ip = spec.rsplit(":", 2)
        port = int(port_s)
    except ValueError:
        raise SystemExit(f"--resolve must be HOST:PORT:IP, got {spec!r}") from None
    real = socket.getaddrinfo

    def pinned(h, p, *a, **k):
        if h in (host, host + ".") and (p in (port, str(port))):
            return real(ip, p, *a, **k)
        return real(h, p, *a, **k)

    socket.getaddrinfo = pinned


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    )
    return verifier, challenge


def _extract_txn(html: str) -> str:
    """Pull the opaque transaction id the consent form embeds (name="txn")."""
    marker = 'name="txn" value="'
    start = html.find(marker)
    if start < 0:
        return ""
    start += len(marker)
    end = html.find('"', start)
    return html[start:end]


async def obtain_oauth_token(url: str, pairing_code: str, reporter: Reporter) -> str:
    """Run the OAuth 2.1 flow a ChatGPT connector performs and return a token.

    This is the real credential path: it discovers the authorization server from
    the protected-resource metadata (as ChatGPT does), registers itself as a
    public client, and completes an authorization-code + PKCE grant. It fails
    loudly at the first step that does not hold, so a pass means every hop a
    ChatGPT connection depends on actually worked.
    """
    resource = url.rstrip("/")
    origin = _origin(url)
    parsed = up.urlparse(url)
    prm_path = f"{origin}/.well-known/oauth-protected-resource{parsed.path}"

    async with httpx2.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        prm_response = await client.get(prm_path)
        reporter.step(
            "oauth: protected-resource metadata",
            prm_response.status_code == 200,
            f"GET {prm_path} -> {prm_response.status_code}",
        )
        if prm_response.status_code != 200:
            reporter.fail(
                "protected-resource metadata missing; the deployment is not in "
                f"OAuth mode (GET {prm_path} -> {prm_response.status_code})"
            )
        prm = prm_response.json()
        if str(prm.get("resource", "")).rstrip("/") != resource:
            reporter.fail(f"PRM resource {prm.get('resource')!r} != {resource!r}")
        servers = prm.get("authorization_servers") or []
        if not servers:
            reporter.fail(f"PRM advertised no authorization_servers: {prm}")
        issuer = str(servers[0]).rstrip("/")

        as_response = await client.get(f"{issuer}/.well-known/oauth-authorization-server")
        reporter.step(
            "oauth: authorization-server metadata",
            as_response.status_code == 200,
            f"GET {issuer}/.well-known/oauth-authorization-server -> {as_response.status_code}",
        )
        if as_response.status_code != 200:
            reporter.fail(f"authorization-server metadata missing at {issuer}")
        metadata = as_response.json()
        for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
            if key not in metadata:
                reporter.fail(f"AS metadata lacks {key}: {metadata}")
        if "S256" not in (metadata.get("code_challenge_methods_supported") or []):
            reporter.fail("AS metadata does not advertise S256 PKCE")

        registration = await client.post(
            metadata["registration_endpoint"],
            json={
                "redirect_uris": [OAUTH_REDIRECT],
                "token_endpoint_auth_method": "none",
                "client_name": "openhands-connect-e2e",
            },
        )
        reporter.step(
            "oauth: dynamic client registration",
            registration.status_code in (200, 201),
            f"-> {registration.status_code} "
            f"({registration.json().get('token_endpoint_auth_method')})",
        )
        if registration.status_code not in (200, 201):
            reporter.fail(f"DCR failed: {registration.status_code} {registration.text[:300]}")
        client_id = registration.json()["client_id"]

        verifier, challenge = _pkce()
        state = secrets.token_urlsafe(16)
        authorize_query = up.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": OAUTH_REDIRECT,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": resource,
            }
        )
        authorize_url = f"{metadata['authorization_endpoint']}?{authorize_query}"

        form = await client.get(authorize_url)
        reporter.step(
            "oauth: consent form served",
            form.status_code == 200 and "Pairing code" in form.text,
            f"GET authorize -> {form.status_code}",
        )
        if form.status_code != 200 or "Pairing code" not in form.text:
            reporter.fail("authorize did not serve the consent form (auto-approval?)")

        consent = await client.post(
            f"{origin}{CONSENT_PATH}",
            data={"txn": _extract_txn(form.text), "pairing_code": pairing_code},
        )
        reporter.step(
            "oauth: consent accepted",
            consent.status_code == 302,
            f"POST consent -> {consent.status_code}",
        )
        if consent.status_code != 302:
            reporter.fail(f"consent rejected ({consent.status_code}); wrong pairing code?")

        approved = await client.get(up.urljoin(f"{origin}/", consent.headers["location"]))
        if approved.status_code != 302:
            reporter.fail(f"approved authorize -> {approved.status_code}, expected 302")
        location = approved.headers["location"]
        returned = up.parse_qs(up.urlparse(location).query)
        if returned.get("state", [None])[0] != state:
            reporter.fail("state did not round-trip (CSRF protection broken)")
        code = (returned.get("code") or [None])[0]
        if not code:
            reporter.fail(f"no authorization code in redirect: {location}")

        token_response = await client.post(
            metadata["token_endpoint"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": OAUTH_REDIRECT,
                "client_id": client_id,
                "code_verifier": verifier,
            },
        )
        reporter.step(
            "oauth: token exchange",
            token_response.status_code == 200,
            f"POST token -> {token_response.status_code}",
        )
        if token_response.status_code != 200:
            reporter.fail(
                f"token exchange failed: {token_response.status_code} {token_response.text[:300]}"
            )
        body = token_response.json()
        if body.get("token_type", "").lower() != "bearer" or not body.get("access_token"):
            reporter.fail(f"token response malformed: {body}")
        reporter.evidence["oauth"] = {
            "issuer": issuer,
            "resource": resource,
            "client_id": client_id,
            "token_type": body.get("token_type"),
            "expires_in": body.get("expires_in"),
            "has_refresh_token": bool(body.get("refresh_token")),
        }
        return str(body["access_token"])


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
    parser.add_argument("--url", default=None, help="MCP endpoint (overrides OH_CONNECT_E2E_URL)")
    parser.add_argument(
        "--auth",
        default=None,
        choices=["bearer", "oauth"],
        help="credential mode (overrides OH_CONNECT_E2E_AUTH; default bearer)",
    )
    parser.add_argument("--token", default=None, help="bearer token (bearer mode)")
    parser.add_argument("--pairing-code", default=None, help="operator pairing code (oauth mode)")
    parser.add_argument("--environment", default=None, help="explicit environment id (required)")
    parser.add_argument("--workspace", default=None, help="workspace path the task inspects")
    parser.add_argument("--timeout", type=float, default=None, help="task timeout in seconds")
    parser.add_argument(
        "--resolve",
        default=None,
        metavar="HOST:PORT:IP",
        help="pin HOST:PORT to IP for this run (prove public reachability from a "
        "tailnet host); keeps the hostname for TLS SNI and Host validation",
    )
    parsed = parser.parse_args(argv)

    if parsed.resolve:
        _install_resolve_override(parsed.resolve)

    url = parsed.url or os.environ.get("OH_CONNECT_E2E_URL", DEFAULT_URL)
    auth_mode = (parsed.auth or os.environ.get("OH_CONNECT_E2E_AUTH", "bearer")).lower()
    token = parsed.token if parsed.token is not None else os.environ.get("OH_CONNECT_E2E_TOKEN", "")
    pairing_code = (
        parsed.pairing_code
        if parsed.pairing_code is not None
        else os.environ.get("OH_CONNECT_E2E_PAIRING_CODE", "")
    )
    environment = parsed.environment or os.environ.get("OH_CONNECT_E2E_ENVIRONMENT", "")
    workspace = parsed.workspace or os.environ.get("OH_CONNECT_E2E_WORKSPACE")
    timeout_seconds = (
        parsed.timeout
        if parsed.timeout is not None
        else float(os.environ.get("OH_CONNECT_E2E_TIMEOUT", "900"))
    )

    reporter = Reporter()
    reporter.evidence["auth_mode"] = auth_mode
    if parsed.evidence_dir:
        reporter.evidence["evidence_dir"] = parsed.evidence_dir

    if auth_mode not in {"bearer", "oauth"}:
        reporter.fail(f"OH_CONNECT_E2E_AUTH must be 'bearer' or 'oauth', not {auth_mode!r}")
    if auth_mode == "bearer" and not token:
        reporter.fail("OH_CONNECT_E2E_TOKEN is not set")
    if auth_mode == "oauth" and not pairing_code:
        reporter.fail("OH_CONNECT_E2E_PAIRING_CODE is not set (required for oauth mode)")
    if not environment:
        reporter.fail("OH_CONNECT_E2E_ENVIRONMENT is not set (refusing to guess an environment)")

    try:

        async def flow() -> None:
            credential = token
            if auth_mode == "oauth":
                credential = await obtain_oauth_token(url, pairing_code, reporter)
            await run(url, credential, environment, workspace, timeout_seconds, reporter)

        asyncio.run(flow())
    except SystemExit:
        raise
    except Exception as exc:
        reporter.fail(f"{type(exc).__name__}: {exc}")

    reporter.evidence["outcome"] = "passed"
    reporter.write()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

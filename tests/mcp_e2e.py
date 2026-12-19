#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.4.0"]
# ///
"""Protocol-level end-to-end test of the sandbox-bash MCP server.

Starts the server over stdio exactly as Claude Code would, lists its tools, and
drives the `bash` tool: create a file, read it back, check identity, a timeout,
output truncation, and that host-shell metacharacters never reach the host.

  uv run tests/mcp_e2e.py --container pg-demo
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
import sys
import uuid
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

REPO = Path(__file__).resolve().parents[1]
SERVER = REPO / "mcp/sandbox-bash/server.py"

results: list[tuple[bool, str]] = []


def check(ok: bool, name: str, detail: str = "") -> None:
    results.append((ok, name))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + ("" if ok else f"\n      {detail[:500]}"))


def text_of(res) -> str:
    return "".join(getattr(c, "text", "") for c in res.content)


async def main(container: str) -> int:
    params = StdioServerParameters(
        command="uv", args=["run", "--quiet", "--script", str(SERVER), "--container", container,
                            "--max-output", "2000", "--default-timeout", "30"],
    )
    async with Client(params) as client:
        tools = await client.list_tools()
        names = [t.name for t in tools.tools]
        check(names == ["bash"], "server exposes exactly one tool: bash", str(names))

        async def bash(cmd: str, **kw) -> str:
            return text_of(await client.call_tool("bash", {"command": cmd, **kw}))

        token = uuid.uuid4().hex
        out = await bash(f"echo {token} > hello.txt && cat ~/workspace/hello.txt")
        check(token in out and "exit code 0" in out, "create a file and read it back", out)

        host = subprocess.run(["docker", "exec", container, "cat", "/home/agent/workspace/hello.txt"],
                              capture_output=True, text=True)
        check(host.stdout.strip() == token, "file is visible to the grader via docker exec", host.stderr)

        out = await bash("id -u; whoami")
        check("1000" in out and "agent" in out, "commands run as uid 1000 (agent)", out)

        out = await bash("cd /tmp && export X=1")
        out = await bash("pwd; echo X=${X:-unset}")
        check("/home/agent/workspace" in out and "X=unset" in out, "each call is a fresh shell in workspace", out)

        out = await bash("exit 3")
        check("exit code 3" in out, "non-zero exit codes are reported", out)

        out = await bash("sleep 30", timeout_seconds=2)
        check("timed out after 2s" in out, "timeouts stop the command", out)
        ps = subprocess.run(["docker", "exec", container, "pgrep", "-fx", "sleep 30"], capture_output=True, text=True)
        check(ps.stdout.strip() == "", "timed-out process is gone inside the container", ps.stdout)

        out = await bash("seq 1 100000")
        check("bytes of output omitted" in out and len(out) < 3000 and out.rstrip().endswith("100000"),
              "huge output is truncated, keeping head and tail", out[-200:])

        # If any of this reached a host shell, it would create /tmp/pg-host-canary-* on the host.
        canary = Path(f"/tmp/pg-host-canary-{token}")
        await bash(f"echo hi; touch {canary}; $(touch {canary}); `touch {canary}`")
        await bash(f"'; touch {canary}; echo '")
        check(not canary.exists(), "shell metacharacters never run on the host", str(canary))

        out = await bash("cat < /dev/stdin | wc -c")
        check("exit code 0" in out and out.strip().endswith("0"), "stdin is closed (EOF), no hang", out)

    failed = [n for ok, n in results if not ok]
    print(f"\n{len(results) - len(failed)}/{len(results)} MCP checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", default="pg-demo")
    sys.exit(asyncio.run(main(ap.parse_args().container)))

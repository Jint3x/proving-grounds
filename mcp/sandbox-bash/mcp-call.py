#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.4.0"]
# ///
"""Call the sandbox-bash MCP server's `bash` tool once, from the command line.

It starts server.py over stdio and speaks real MCP to it (initialize, tools/call),
so it exercises the same path Claude Code uses. Handy for debugging, and as a
bridge for agents that cannot load MCP servers themselves.

  uv run mcp/sandbox-bash/mcp-call.py [--container pg-demo] [--timeout 60] -- 'ls -la'
  echo 'ls -la' | uv run mcp/sandbox-bash/mcp-call.py -      # command from stdin
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from mcp import Client
from mcp.client.stdio import StdioServerParameters

SERVER = Path(__file__).resolve().parent / "server.py"


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--container", help="defaults to the server's own resolution (env / active sandbox)")
    ap.add_argument("--timeout", type=int, help="timeout_seconds for this call")
    ap.add_argument("--max-output", type=int, help="passed to the server (characters returned)")
    ap.add_argument("--allow-runc", action="store_true", help="passed to the server")
    ap.add_argument("command", nargs="+", help="the command; '-' reads it from stdin")
    a = ap.parse_args()
    command = sys.stdin.read() if a.command == ["-"] else " ".join(a.command)

    server_args = ["run", "--quiet", "--script", str(SERVER)]
    if a.container:
        server_args += ["--container", a.container]
    if a.allow_runc:
        server_args.append("--allow-runc")
    if a.max_output:
        server_args += ["--max-output", str(a.max_output)]
    call_args: dict = {"command": command}
    if a.timeout:
        call_args["timeout_seconds"] = a.timeout

    async with Client(StdioServerParameters(command="uv", args=server_args)) as client:
        res = await client.call_tool("bash", call_args)
    print("".join(getattr(c, "text", "") for c in res.content))
    return 1 if res.is_error else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

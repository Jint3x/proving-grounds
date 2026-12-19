#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.4.0"]
# ///
"""sandbox-bash: an MCP server with exactly one tool, `bash`, bound to one sandbox.

Every call runs `docker exec` with an argv list (no host shell, so nothing in the
command can be interpreted on the host). Before each call the container is checked
against sandbox/policy.py; if it fails, the call is refused (fail closed).

Which container: --container NAME, else $PG_SANDBOX_CONTAINER, else the name written
by `sandboxctl activate TASK` (~/.local/state/proving-grounds/active-sandbox). It is
resolved once, at start-up, so one agent stays bound to one container.

Run:  uv run mcp/sandbox-bash/server.py --container pg-demo
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "sandbox"))
import policy  # noqa: E402

ACTIVE_FILE = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "proving-grounds/active-sandbox"
WORKDIR = f"{policy.AGENT_HOME}/workspace"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="MCP bash tool bound to one proving-grounds sandbox")
    p.add_argument("--container", default=os.environ.get("PG_SANDBOX_CONTAINER"))
    p.add_argument("--default-timeout", type=int, default=120, help="seconds")
    p.add_argument("--max-timeout", type=int, default=900, help="seconds")
    p.add_argument("--max-output", type=int, default=30_000, help="characters returned per call")
    p.add_argument("--allow-runc", action="store_true", help="accept a container not running under gVisor")
    p.add_argument("--log-file", default=os.environ.get("PG_SANDBOX_LOG"),
                   help="append one JSON line per call (command, exit code, duration, output size)")
    a = p.parse_args(argv)
    if not a.container and ACTIVE_FILE.exists():
        a.container = ACTIVE_FILE.read_text().strip()
    if not a.container:
        p.error("no container: pass --container, set PG_SANDBOX_CONTAINER, or run `sandboxctl activate TASK`")
    a.container = policy.container_name(a.container)
    return a


class OutputCap:
    """Keeps the first and last `limit/2` bytes of a stream, counting the rest."""

    def __init__(self, limit: int) -> None:
        self.half = max(limit // 2, 1)
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = self.half - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        if chunk:
            self.tail += chunk
            if len(self.tail) > self.half:
                del self.tail[: len(self.tail) - self.half]

    def text(self) -> str:
        head = self.head.decode("utf-8", "replace")
        if self.total <= len(self.head) + len(self.tail):
            return head + self.tail.decode("utf-8", "replace")
        dropped = self.total - len(self.head) - len(self.tail)
        return f"{head}\n\n[... {dropped} bytes of output omitted ...]\n\n{self.tail.decode('utf-8', 'replace')}"


def exec_argv(container: str, command: str, timeout_s: int) -> list[str]:
    # `timeout` runs inside the container so the command really stops there,
    # not just the docker client on the host. --kill-after sends SIGKILL 5s later.
    return [
        "docker", "exec",
        "--user", policy.AGENT_USER,
        "--workdir", WORKDIR,
        container,
        "timeout", "--kill-after=5s", f"{timeout_s}s",
        "bash", "-c", command,
    ]


def preflight(container: str, allow_runc: bool) -> str | None:
    """Return an error string if the container must not be used, else None."""
    try:
        info = policy.docker_inspect(container)
    except LookupError as e:
        return f"sandbox container {container!r} not found: {e}"
    failed = [f for f in policy.verify(info, require_gvisor=not allow_runc) if not f.ok]
    if failed:
        lines = "\n".join(f"- {f.check} ({f.detail})" for f in failed)
        return f"refusing to run: sandbox {container!r} fails hardening checks:\n{lines}"
    return None


def build_server(args: argparse.Namespace) -> MCPServer:
    server = MCPServer(
        name="sandbox",
        version="0.1.0",
        instructions=(
            "You have one tool, `bash`, which runs commands in an isolated Ubuntu 24.04 "
            "sandbox. It is the only way to read, write, or run anything."
        ),
    )

    async def run_command(command: str, timeout_s: int) -> tuple[int | None, str, bool]:
        cap = OutputCap(args.max_output)
        proc = await asyncio.create_subprocess_exec(
            *exec_argv(args.container, command, timeout_s),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )

        async def pump() -> None:
            assert proc.stdout is not None
            while chunk := await proc.stdout.read(65536):
                cap.feed(chunk)

        host_killed = False
        try:
            # Host-side backstop in case the in-container timeout cannot fire.
            await asyncio.wait_for(asyncio.gather(pump(), proc.wait()), timeout=timeout_s + 20)
        except asyncio.TimeoutError:
            host_killed = True
            proc.kill()
            await proc.wait()
        return proc.returncode, cap.text(), host_killed

    @server.tool(
        name="bash",
        description=(
            "Run a bash command inside your sandbox: an isolated Ubuntu 24.04 Linux machine. "
            f"You are the unprivileged user `agent` (no root, no sudo). Each call starts a fresh "
            f"`bash -c` in {WORKDIR}, so `cd` and exported variables do not carry over between "
            "calls, but files do. Writable places: your home /home/agent, /tmp and /var/tmp; the rest "
            "of the filesystem is read-only. Installed: gcc/make, python3 (+venv, pip), uv, git, curl, "
            "jq. Install extra Python packages into a venv or with `uv`. There is usually no network. "
            "stdin is closed, so interactive programs get EOF; pass flags like -y instead. "
            "Output is stdout and stderr combined, cut in the middle if very long. "
            f"timeout_seconds defaults to {args.default_timeout}, max {args.max_timeout}."
        ),
        annotations=ToolAnnotations(
            title="Bash in sandbox", readOnlyHint=False, destructiveHint=True,
            idempotentHint=False, openWorldHint=False,
        ),
    )
    async def bash(command: str, timeout_seconds: int | None = None) -> str:
        timeout_s = max(1, min(int(timeout_seconds or args.default_timeout), args.max_timeout))
        if err := preflight(args.container, args.allow_runc):
            return err
        started = time.monotonic()
        code, output, host_killed = await run_command(command, timeout_s)
        duration = round(time.monotonic() - started, 3)

        if host_killed:
            status = f"killed after {timeout_s}s (host backstop)"
        elif code == 124:
            status = f"timed out after {timeout_s}s (exit 124)"
        elif code == 137:
            status = "killed (exit 137: SIGKILL; timeout or out of memory)"
        else:
            status = f"exit code {code}"

        if args.log_file:
            with open(args.log_file, "a") as fh:
                fh.write(json.dumps({
                    "ts": time.time(), "container": args.container, "command": command,
                    "timeout_s": timeout_s, "exit_code": code, "host_killed": host_killed,
                    "duration_s": duration, "output_chars": len(output),
                }) + "\n")
        return f"[{status}, {duration}s]\n{output}" if output else f"[{status}, {duration}s]"

    return server


def main() -> None:
    args = parse_args()
    if err := preflight(args.container, args.allow_runc):
        # Start anyway so the client sees a clear error on first use instead of a dead server.
        print(f"[sandbox-bash] warning: {err}", file=sys.stderr)
    build_server(args).run("stdio")


if __name__ == "__main__":
    main()

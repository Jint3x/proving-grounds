# sandbox-bash MCP server

An MCP server with exactly **one** tool, `bash`, bound to **one** sandbox container.

```
Claude Code ──stdio (JSON-RPC)──▶ server.py ──argv──▶ docker exec --user 1000:1000 pg-TASK timeout ... bash -c "<command>"
```

- **No host shell, ever.** The command string is handed to `docker exec` as a single argv
  element. `;`, `$(...)`, backticks or quotes in it are only interpreted by `bash` *inside*
  the container. The e2e test proves this with a host canary.
- **Fail closed.** Before every call it runs the same `verify()` as `sandboxctl` (gVisor,
  non-root, no caps, no mounts, limits ...). If the container drifted, the call is refused.
- **Timeouts that really stop things.** `timeout --kill-after=5s` runs inside the container
  (so the process dies there, not just the docker client), plus a host-side backstop.
- **Bounded output.** stdout+stderr are streamed and capped (default 30,000 chars), keeping
  the head and the tail, so a `cat` of a huge file cannot flood the agent's context.
- **stdin is closed**, so interactive programs get EOF instead of hanging.
- **Optional audit log**: `--log-file calls.jsonl` (or `PG_SANDBOX_LOG`) appends one line per
  call: command, exit code, duration, output size. Useful for eval transcripts.

## Which container

Resolved once at start-up, so one agent stays bound to one box:

1. `--container NAME` (a task name like `demo` becomes `pg-demo`)
2. `$PG_SANDBOX_CONTAINER`
3. whatever `sandbox/sandboxctl activate TASK` wrote to `~/.local/state/proving-grounds/active-sandbox`

## Run it

Needs Docker, `uv` (dependencies are declared inline, PEP 723) and the repo checkout
(it imports `sandbox/policy.py`).

```bash
uv run mcp/sandbox-bash/server.py --container demo                  # speaks MCP on stdio
uv run mcp/sandbox-bash/mcp-call.py --container demo -- 'uname -a'  # one call from the shell
uv run tests/mcp_e2e.py --container pg-demo                         # protocol-level test suite
```

To give it to a Claude Code subagent, see [`agents/`](../../agents/).

Options: `--default-timeout 120`, `--max-timeout 900`, `--max-output 30000`,
`--allow-runc` (accept a non-gVisor container), `--log-file PATH`.

Built on the official MCP Python SDK 2.x (`mcp==2.4.0`, `MCPServer`, the successor of `FastMCP`).

# agents/

Claude Code subagent definitions for the agent under test.

## sandboxed-worker

[`sandboxed-worker.md`](sandboxed-worker.md) has:

```yaml
tools: mcp__sandbox__bash        # allowlist: this one tool, nothing else
mcpServers:
  - sandbox:                     # inline server: starts with this subagent, only it sees it
      type: stdio
      command: uv
      args: ["run", "--quiet", "--script", "mcp/sandbox-bash/server.py"]
omitClaudeMd: true               # the agent under test doesn't see your CLAUDE.md
```

So the agent can't read your files, run host commands, browse, or message anyone: the
only thing it can do is run commands inside the active sandbox.

### Use it (on your computer)

```bash
sudo sandbox/host-setup.sh
sandbox/sandboxctl build
sandbox/sandboxctl create task1 && sandbox/sandboxctl activate task1
agents/install.sh                # copies to ~/.claude/agents with absolute paths
claude                           # then: "Use the sandboxed-worker agent to ..."
docker exec pg-task1 ls -la /home/agent/workspace      # grade what it left behind
sandbox/sandboxctl destroy task1
```

Claude Code watches `~/.claude/agents/` and `.claude/agents/`, so a running session picks up
new or edited agents within seconds. Inline MCP servers from a *project's* `.claude/agents/`
load only once you trust that folder.

### Why this matters (observed 2026-12-19)

In the cloud workspace the agent file could not be loaded (that session's agent list is fixed
by the host), so the first live run used a general-purpose subagent told to act *only* through
`mcp/sandbox-bash/mcp-call.py`. It completed the task through the sandbox, but it also made one
stray call to an unrelated tool it had been told not to use. Instructions are not a boundary:
the `tools:` allowlist is. Run real evals with this agent file, where the restriction is
enforced by Claude Code.

### Many tasks in parallel

The MCP server binds to the active sandbox when the subagent starts. To run several at once,
copy the file per task with an explicit container, e.g. `args: [..., "--container", "task7"]`,
or set `env: {PG_SANDBOX_CONTAINER: pg-task7}` in the inline server definition.

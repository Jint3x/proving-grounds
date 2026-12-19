# proving-grounds

Reusable tooling for learning to build LLM and agent evals by doing.

- **Where things stand:** [docs/status-and-next-steps.md](docs/status-and-next-steps.md)
- **Learning plan** (Labs 0-8): [claude.ai artifact](https://claude.ai/artifact/46YBvQETieFavVgJPP7rVF)
- **Glossary of 100 eval terms:** [docs/glossary-top-100-terms.md](docs/glossary-top-100-terms.md)

The core idea: the **agent under test runs outside the box**, and its only way to
touch anything is a single `bash` tool that executes inside a hardened, throwaway
container. Graders and humans can then inspect the container after the run.

```
 ┌──────────────────────────── host (eval runner) ─────────────────────────────┐
 │                                                                              │
 │  Claude Code subagent ──(MCP stdio)──▶ sandbox-bash MCP server               │
 │  tools: [bash] only                        │  docker exec (argv, no shell)   │
 │                                            ▼                                 │
 │                     ┌──────────── gVisor (runsc) ────────────┐               │
 │                     │ pg-sandbox container                    │               │
 │                     │ uid 1000, cap-drop ALL, no-new-privs,  │               │
 │                     │ read-only rootfs, no network, limits   │               │
 │                     └─────────────────────────────────────────┘               │
 └──────────────────────────────────────────────────────────────────────────────┘
```

## Layout

| Folder | What it holds |
| --- | --- |
| [`sandbox/`](sandbox/) | Hardened Ubuntu image, `sandboxctl` to create/inspect/destroy task containers, host setup (Docker + gVisor) |
| [`mcp/sandbox-bash/`](mcp/sandbox-bash/) | MCP server exposing one `bash` tool bound to one container |
| [`agents/`](agents/) | Claude Code subagent definitions (e.g. an agent whose only tool is the sandbox bash) |
| [`tests/`](tests/) | Hardening checks, escape attempts, MCP end-to-end test |
| [`docs/`](docs/) | [Status and next steps](docs/status-and-next-steps.md), [step-by-step walkthrough](docs/walkthrough.md), [container escape study guide](docs/container-escape-study.md), [glossary](docs/glossary-top-100-terms.md) |

## Quick start

```bash
sudo sandbox/host-setup.sh            # start dockerd, install + register gVisor (runsc)
sandbox/sandboxctl build              # build proving-grounds/sandbox:latest
sandbox/sandboxctl create demo        # hardened container named pg-demo
tests/run-all.sh                      # hardening + escape attempts + MCP e2e
sandbox/sandboxctl destroy demo
```

New here? Start with [`docs/walkthrough.md`](docs/walkthrough.md).

Then copy (or symlink) [`agents/sandboxed-worker.md`](agents/sandboxed-worker.md)
into `.claude/agents/` of the project you run Claude Code from, and delegate to it.
See [`agents/README.md`](agents/README.md).

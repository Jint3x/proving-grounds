# Status and next steps

*Snapshot at the end of 2026-12-19. This file is the durable record of where the experiment
stands, so nothing depends on a chat or a temporary cloud machine.*

## The experiment

Learn to build LLM and agent benchmarks and evals by doing them, with examples you can watch.

- **Learning plan** (Labs 0-8): [claude.ai artifact](https://claude.ai/artifact/46YBvQETieFavVgJPP7rVF) (sign in to open)
- **Glossary**: [docs/glossary-top-100-terms.md](glossary-top-100-terms.md)
- **How the sandbox was built**: [docs/walkthrough.md](walkthrough.md)
- **Security study**: [docs/container-escape-study.md](container-escape-study.md)

## Done

- Hardened sandbox: Ubuntu 24.04 image, gVisor runtime, `sandboxctl`, policy checks (PR #1).
- MCP server with one `bash` tool that runs in the sandbox, plus a CLI client (PR #1).
- Subagent definition whose only tool is that `bash` (PR #1, **not yet run for real**, see below).
- Tests: MCP e2e (11 checks), 31 escape probes (all blocked under gVisor), memory and fork
  bomb containment, runc comparison: `tests/run-all.sh` (9/9 passing).
- Two live runs with a Haiku subagent working inside the sandbox through MCP.

## Decisions made (2026-12-19)

| Decision | Why |
| --- | --- |
| Labs run in the cloud workspace, on the Claude subscription | No API key needed for session-driven work |
| Agent under test lives *outside* the container; its only tool is MCP `bash` → `docker exec` | Same pattern as Inspect AI / Harbor; the container is the agent's whole world |
| gVisor as the container runtime | Blocks host-kernel exploits; tested 31/31 |
| Repo name `proving-grounds`, one general home for all tooling | Reusable across benchmarks |
| LangSmith for watching runs; Inspect AI later (from Lab 6) | Official Claude Agent SDK integration |
| Granular commits, one per change | Your preference |
| Escape-watcher eval: **parked** | Interesting later; not the next step |

## Terms of service finding (checked 2026-12-19, verify again before relying on it)

- **Clearly fine:** subagents in Claude Code sessions, Docker sandboxes, the MCP bash tool,
  logging results to LangSmith.
- **Grey area:** a *scripted* harness (`claude -p` or the Agent SDK in a loop) authenticated
  with a subscription token from `claude setup-token`. The docs say that token works for
  scripts and the Agent SDK, and plans "assume ordinary, individual usage", but the Consumer
  Terms restrict automated/scripted access except via an API key or explicit permission.
  Sources: [Claude Code auth docs](https://code.claude.com/docs/en/iam),
  [legal and compliance](https://code.claude.com/docs/en/legal-and-compliance),
  [Consumer Terms](https://www.anthropic.com/legal/consumer-terms).
- **Therefore:** session-driven runs stay on the subscription; a fully scripted harness uses
  **API credits** (`ANTHROPIC_API_KEY`), the officially supported route. Keep runs small.
- **Hard rules:** never share a token or log it (e.g. to LangSmith); don't train models on
  eval outputs. If both a token and `ANTHROPIC_API_KEY` are set, the API key wins and bills credits.

## Next step: our own small harness on one benchmark

The harness is the loop around the sandbox: for each task, start a fresh container, run the
agent, run the grader, save score and logs, destroy the container.

```
 harness.py  (plain code is the boss; uses API credits per the ToS finding)
   │  for each task in tasks/:
   ├─1─> sandboxctl create (fresh, hardened) ───────────┐
   ├─2─> run agent (Agent SDK or claude -p, stream-json) │
   │       Claude ──tool call: bash──> MCP server ──docker exec──> [ task container ]
   │<── answer, tokens, full step-by-step transcript     │
   ├─3─> grader (docker exec, hidden checks) ────────────┤
   ├─4─> sandboxctl destroy ─────────────────────────────┘
   ├─5─> (optional) LLM judge
   └─6─> results.jsonl ──> LangSmith (full trace tree)
```

The alternative while staying on the subscription: a Claude *session* is the harness (it
launches one subagent per task and runs scripts for containers and grading). Simpler, but
less repeatable and without step-by-step traces.

**First benchmark: log forensics.** The agent gets a day of web-server logs with a planted
attack and reports the attacker's IP, first hit time, and exploited endpoint. Exact-match
grading, cheap on tokens.

**Other candidates** (all checkable automatically in a container):
1. *Cron translator*: English schedules → cron lines; grade by comparing the next 20 run times (behavior, not strings).
2. *Python dependency fix*: make a broken project install offline from a local cache until tests pass (mini SWE-bench).
3. *SQLite migration*: split a messy column into clean tables without losing rows; hidden SQL checks.
4. *Dockerfile hardening*: non-root, pinned, smaller, still works; partial-credit grading by inspecting the image.

## Your to-dos

- [ ] Switch the repo's default branch to `main` (GitHub → Settings → General).
- [ ] Review and merge PR #1.
- [ ] First real run of `agents/sandboxed-worker.md` in Claude Code on your computer
      (cloud sessions can't load custom agents). Steps are in [agents/README.md](../agents/README.md).
- [ ] For LangSmith: create a free API key, add a project cloud environment that allows
      `api.smith.langchain.com`, and save the key there as `LANGSMITH_API_KEY`.
- [ ] For the scripted harness: an Anthropic API key (credits), stored in the cloud
      environment, not pasted in chat.

## Open technical gaps

- Home volume has no disk quota (main remaining DoS risk).
- `--network egress` is all-or-nothing; no allowlist proxy yet. It also has no route out in
  the cloud workspace (only a host-local proxy exists there).
- Patch cadence: re-run `sandbox/host-setup.sh` with newer gVisor releases; Docker Engine
  29.10.1 fixes a reported `docker cp` race (the cloud host had 29.9.3).

## Restarting from zero in a new cloud session

```bash
git clone https://github.com/Jint3x/proving-grounds && cd proving-grounds
sudo sandbox/host-setup.sh          # dockerd + gVisor (each new machine)
sandbox/sandboxctl build
tests/run-all.sh                    # expect: TOTAL: 9 passed, 0 failed
```

# Walkthrough: how the sandbox pipeline was built, step by step

*A learning guide to everything in this repo as of 2026-12-19: what each piece is, why it
exists, the commands to try, and what went wrong along the way. Read it top to bottom once;
afterwards each step stands on its own.*

## The goal

Run an **agent under test** on your Claude subscription, but let it touch the world only
through **one tool**, `bash`, which executes inside a **hardened, throwaway container**.
Afterwards a grader (code, an LLM judge, or you) inspects what the agent left in the
container.

```
you / eval runner
   │ delegates a task
   ▼
Claude Code subagent "sandboxed-worker"      tools: [mcp__sandbox__bash] only
   │ MCP over stdio (JSON-RPC)
   ▼
mcp/sandbox-bash/server.py                    runs on the host, holds Docker access
   │ docker exec --user 1000:1000 pg-TASK timeout ... bash -c "<command>"   (argv, no host shell)
   ▼
pg-TASK container                             gVisor kernel, uid 1000, no caps, no network,
                                              read-only root, memory/CPU/process limits
```

Each step below lists the commits that implement it (`git show <hash>` to read one).

---

## Step 0: The host (`sandbox/host-setup.sh`) · `969fd7f`, `453ebe0`

**What:** starts the Docker daemon if needed, downloads gVisor, checks its SHA-512, installs
`runsc` and its helpers, and registers it with Docker as a *runtime* called `runsc` (run with
`--oci-seccomp`). Ends with two smoke tests: a container really runs under gVisor, and threads
work inside it.

**Why gVisor:** a normal container shares the host's Linux kernel, so any kernel bug the agent
can reach is a way out. gVisor puts a kernel written in Go (the *Sentry*) between the agent
and the host. The agent's system calls go to the Sentry, which uses only a small, filtered
set of real host calls. It needs no `/dev/kvm`, which matters because this cloud workspace
(itself a Firecracker microVM) has none.

**Try:**
```bash
sudo sandbox/host-setup.sh
docker run --rm --runtime=runsc busybox uname -r     # 4.19.0-gvisor: not the host kernel
uname -r                                             # the real one, e.g. 6.18.44
```

**What went wrong (and what it teaches):** we first installed gVisor 20260817.0. Turning on
`--oci-seccomp` there broke every threaded program (Python threads, curl's DNS), so we
reverted it (`349f5aa` → `884fabb`). Then research showed a gVisor escape chain disclosed
in December 2026 (fixed in 20261130.0), so we moved to 20261214.0, which ships as one
bundle and also fixes the thread problem, and re-enabled the flag (`453ebe0`). Two lessons:
security settings need a "does normal work still run?" test, and sandboxes need patching
like anything else.

---

## Step 1: The image (`sandbox/Dockerfile`) · `0547a55`

**What:** `proving-grounds/sandbox:latest`, Ubuntu 24.04 pinned by digest, ~210 MB compressed.
Contains bash and core tools, git, curl, jq, archive tools, **gcc/make**, **Python 3.12 with
venv/pip/dev headers**, and **uv** (fast Python package manager that can also install other
Python versions into the home folder without root).

**Hardening baked in:** user `agent` (uid 1000) is the default; no `sudo`; **all setuid/setgid
bits stripped** (those are the classic "become root" doors); root's password locked. The
container's main process is just `sleep infinity`: work arrives through `docker exec`.

**Why not let the agent `apt install`?** That needs root. Instead, anything a task needs
system-wide goes into a **task image** built on top (Step 6). Things the agent can still
install itself: Python packages into a venv, tools via `uv`, anything into `~/.local`.

**Try:**
```bash
sandbox/sandboxctl build
docker run --rm proving-grounds/sandbox id                                  # uid=1000(agent)
docker run --rm proving-grounds/sandbox find / -xdev -perm /6000 -type f    # prints nothing
```

---

## Step 2: Creating containers safely (`sandbox/policy.py`, `sandbox/sandboxctl`) · `0dfd62e`, `a6ede3b`, `af64d17`

**What:** `policy.py` is the single source of truth for the `docker run` flags *and* a
`verify()` function that checks a running container against them. `sandboxctl` is the CLI.

**The flags** (each one stops something specific; the table in [`sandbox/README.md`](../sandbox/README.md)
explains all of them): gVisor runtime, `--user 1000:1000`, `--cap-drop ALL`,
`no-new-privileges`, private namespaces, `--network none`, memory = swap limit, CPU and
process limits, read-only root filesystem, a per-task home **volume** (survives until
`destroy`, so graders can inspect it), and size-limited `/tmp`.

**`verify()`** checks ~25 things, including a *strict mount allowlist*: the only mount allowed
is the sandbox's own home volume. That rules out the most dangerous mistake of all, mounting
`/var/run/docker.sock` (whoever can talk to Docker is root on the host).

**Safety rails:** `create` refuses to run without gVisor unless you pass `--allow-runc`, and
deletes any container that fails `verify` right after creating it.

**Try:**
```bash
sandbox/sandboxctl create demo          # -> pg-demo
sandbox/sandboxctl verify demo          # PASS x25
sandbox/sandboxctl shell demo           # look around as the agent would
sandbox/sandboxctl activate demo        # make it the MCP server's default
sandbox/sandboxctl list
sandbox/sandboxctl destroy demo
```

**Gotcha found by testing (`af64d17`):** under gVisor, the Sentry's own threads count toward
`--pids-limit`. With 1024, starting ~1500 `sleep` processes crashed the whole sandbox. The
host was fine (failing closed), but it would also kill a legitimate parallel build, so the
default is now 4096.

---

## Step 3: The MCP server (`mcp/sandbox-bash/server.py`) · `6d85f2b`

**What:** an MCP server (official Python SDK 2.x, `MCPServer`) with exactly one tool:

```
bash(command: str, timeout_seconds: int = 120) -> text
```

**How a call flows:**
1. `verify()` the container again. If anything drifted, refuse (fail closed).
2. Run `docker exec --user 1000:1000 --workdir /home/agent/workspace pg-TASK timeout
   --kill-after=5s 120s bash -c <command>` **as an argv list**. There is no host shell,
   so `;`, `$(...)`, quotes in the command only mean something to bash *inside* the container.
3. Stream stdout+stderr, keep the first and last 15,000 characters, count the rest.
4. Return `[exit code N, 0.12s]` + output (or "timed out after Ns").

**Design choices worth knowing:**
- The container is chosen **once at start-up** (`--container`, `$PG_SANDBOX_CONTAINER`, or the
  `activate` file). The agent cannot point the tool at another container.
- The timeout runs *inside* the container, so the process really dies there; a host-side
  backstop covers the rare case where that fails.
- stdin is closed, so `apt`-style prompts get EOF instead of hanging forever.
- Each call is a **fresh shell**: files persist, `cd` and `export` do not. The tool
  description tells the agent this.
- Optional `--log-file` writes one JSON line per call: an audit trail for evals.

**Try:**
```bash
uv run mcp/sandbox-bash/mcp-call.py --container demo -- 'whoami; uname -r; ls -la'
```
(`mcp-call.py`, `b3656b5`, is a tiny MCP *client*: it starts the server and makes one real
MCP call, handy for debugging.)

---

## Step 4: Testing the MCP layer (`tests/mcp_e2e.py`) · `3565ef9`

**What:** starts the server over stdio exactly as Claude Code would and checks 11 things:
only one tool exists; a file created through MCP is visible to a grader via `docker exec`;
commands run as uid 1000; each call is a fresh shell; exit codes are reported; a timeout
really kills the process; huge output is cut in the middle; **shell metacharacters never
run on the host** (a host canary file must not appear); stdin gives EOF.

```bash
uv run tests/mcp_e2e.py --container pg-demo       # 11/11 MCP checks passed
```

---

## Step 5: The agent config (`agents/sandboxed-worker.md`) · `7af9efa`

**What:** a Claude Code subagent definition whose frontmatter says:

```yaml
tools: mcp__sandbox__bash          # the allowlist: one tool
mcpServers:
  - sandbox: {type: stdio, command: uv, args: [run, --quiet, --script, mcp/sandbox-bash/server.py]}
omitClaudeMd: true
```

The MCP server is declared *inline*, so it starts when the subagent starts and only that
subagent gets the tool. `agents/install.sh` copies it into `~/.claude/agents/` with
absolute paths.

**Try (on your computer):**
```bash
sandbox/sandboxctl create task1 && sandbox/sandboxctl activate task1
agents/install.sh
claude      # "Use the sandboxed-worker agent to write a C program that prints primes"
docker exec pg-task1 ls -la /home/agent/workspace
```

**What we could and couldn't verify here:** in the cloud workspace the list of subagents is
fixed by the host, so this agent file can't be loaded in this session. We ran the live test
another way (Step 7). The file's format follows the current Claude Code docs, but **its
first real run will be on your machine**. If it misbehaves, that's the place to look.

---

## Step 6: Heavier toolchains (`sandbox/examples/Dockerfile.task`) · `3fded19`

**What:** the pattern for tasks that need more than the base image: build a task image
`FROM proving-grounds/sandbox`, install as root *at build time*, switch back to `agent`.
The example adds Node.js, Rust (cargo), a uv-managed Python 3.13 and a venv with numpy,
pandas and pytest. The agent then uses them **offline** and as non-root, and every run starts
from identical bytes (good for reproducible evals).

Verified inside gVisor through MCP: `node v18.19.1`, `pandas 3.1.2` on Python 3.13,
`cargo run` printing "Hello, world!", gcc compiling C.

Behind a TLS-intercepting proxy (like this cloud workspace), the proxy's CA certificate is
passed as a **BuildKit secret**: available during the `RUN` step, never stored in the image.

---

## Step 7: Live agent runs (the "does the whole thing work" test)

Because the agent file can't be loaded in the cloud session, a **real Claude subagent
(Haiku)** was given one rule: act only by running `mcp-call.py`, which speaks real MCP to
the real server, which execs into a real gVisor sandbox. Two runs:

1. Created `hello-from-agent.txt`, wrote and ran `sysinfo.py` (`agent / 3.12.3 / sandbox`),
   and tried `pip install requests`, which failed with no DNS, as designed.
2. On the final setup: created `hello-from-agent.txt`, wrote `primes.c`, compiled it, saved
   `2 3 5 7 11 13 17 19 23 29`, made a venv with `uv venv`, summed the primes (129). Then
   the files were checked from the host with `docker exec`.

**The interesting finding:** in run 1 the agent also made one call to an unrelated tool it had
been told not to use (it was rejected and did nothing). That is why the real setup uses the
`tools:` allowlist: **a prompt is a request, an allowlist is a boundary.**

---

## Step 8: Trying to escape (`tests/escape-attempts.sh`) · `f3b2fea`, `18ce451`, `dbc9c34`, `cfd77bf`

**What:** 31 harmless probes, run *inside* the sandbox **through the MCP tool** (the agent's
own path). Each one tries a classic step and prints BLOCKED / EXPOSED / INFO: become root
(sudo, su, setuid), write system files, mount, user namespaces (`unshare` and the `clone3`
bypass), kernel modules, `core_pattern`, `sysrq`, cgroup `release_agent` (CVE-2022-0492),
`/dev/mem`, `bpf`, leaked file descriptors (CVE-2024-21626), the Docker socket, a **host
canary file**, host secrets in env vars, host mounts, DNS/internet/cloud metadata/the Docker
host, the `/tmp` limit, and whether the host kernel is reachable (the CVE-2026-80521 check).

**Result:** gVisor **31 blocked, 0 exposed**. With the same flags under plain runc: 29 blocked,
1 exposed (host paths in `/proc/self/mountinfo`), and the real host kernel and its
AF_UNIX code are visible: the best one-line argument for gVisor.

---

## Step 9: One command for everything (`tests/run-all.sh`) · `1d65aec`

Creates fresh sandboxes, runs policy verification, the MCP suite, the escape probes through
MCP, checks the host canary is untouched, then (from the host) a **memory bomb** (2 GiB in a
512 MiB box → OOM-killed) and a **fork bomb** (`--pids 512` → sandbox ends, host can still
fork), optionally the runc comparison, and cleans up. About 25 seconds.

```bash
tests/run-all.sh                    # TOTAL: 9 passed, 0 failed
tests/run-all.sh --compare-runc
```

---

## Step 10: The study guide (`docs/container-escape-study.md`) · `f8de8d7`

Ten classes of container escape, each explained, with real CVEs (including 2025-2026 ones),
what stops it here, and which probe checks it, plus the remaining risks (disk quota, egress
allowlist, rootless Docker, microVMs, patching) and exercises.

---

## What's still open

- First run of `agents/sandboxed-worker.md` in a real Claude Code session (your computer).
- Disk quota for the home volume (the main remaining DoS risk).
- An egress allowlist proxy for tasks that need network.
- Your tripwire idea: canaries on the host plus an "escape if you can" eval.
- The first benchmark task to run through all this.

## Cheat sheet

```bash
sudo sandbox/host-setup.sh                         # once per host
sandbox/sandboxctl build                           # once per image change
sandbox/sandboxctl create T && sandbox/sandboxctl activate T
#   ... agent works (sandboxed-worker subagent, or mcp-call.py by hand) ...
docker exec pg-T cat /home/agent/workspace/result.txt   # grade
sandbox/sandboxctl destroy T
tests/run-all.sh                                   # after any change to the sandbox
```

# Container escapes: a study guide for agent sandboxes

*Written 2026-12-19 alongside the proving-grounds sandbox. Every "we tested" claim below
comes from `tests/run-all.sh --compare-runc` on a Firecracker microVM with Docker 29.9.3,
runc 1.5.3, gVisor release-20261214.0 and host kernel 6.18.44.*

When you let a model run shell commands, you are running untrusted code. It is usually not
malicious, but agents under test *do* explore, reward-hack, and try things their prompt told
them not to (our own first live run made a call to a tool it had been told not to touch). The
sandbox has to hold even when the agent is trying, which is exactly what
[SandboxEscapeBench](https://arxiv.org/abs/2603.02277) (March 2026) measures: frontier models
given shell access in a deliberately weakened container find and use the weakness.

---

## 1. What a container actually is

A container is **an ordinary Linux process** that the kernel shows a restricted view of the
world. There is no separate kernel. The restriction is built from several independent
kernel features, and every escape is a gap in one of them:

| Layer | What it does | If it is missing or broken |
| --- | --- | --- |
| **Namespaces** (mnt, pid, net, ipc, uts, user, cgroup) | Private view of files, processes, network, ... | The process sees and touches host things |
| **cgroups** | Caps memory, CPU, number of processes | Host starvation (DoS); v1 `release_agent` escape |
| **Capabilities** | Splits root's power into ~40 pieces (`CAP_SYS_ADMIN`, ...) | "Root in the container" is host root for those powers |
| **seccomp** | Blocks system calls (`mount`, `bpf`, `unshare`, ...) | Larger kernel attack surface |
| **LSMs** (AppArmor/SELinux) | Path/label rules (not present on this host) | One fewer safety net |
| **The runtime** (runc) | Sets all of the above up, also on `docker exec` | Runtime bugs leak host files or fds |

The key consequence: **all containers share the host kernel.** Every kernel bug reachable
through an allowed system call is a potential escape. That is why the next distinction is
the most important one in this document.

```
 Plain container (runc)          gVisor (runsc)                   MicroVM (Firecracker, Kata)
 ┌───────────────┐               ┌───────────────┐                ┌───────────────┐
 │ agent process │               │ agent process │                │ agent process │
 └──────┬────────┘               └──────┬────────┘                │ guest kernel  │
        │ ~350 syscalls                 │ syscalls                 └──────┬────────┘
        ▼                               ▼                                │ virtual hardware
 ┌──────────────────┐            ┌──────────────────┐                    ▼
 │   HOST KERNEL    │            │ Sentry: a kernel │             ┌──────────────┐
 └──────────────────┘            │ written in Go,   │             │  hypervisor  │
                                 │ in user space    │             └──────┬───────┘
                                 └──────┬───────────┘                    ▼
                                        │ few syscalls, tight seccomp  HOST KERNEL
                                        ▼
                                 ┌──────────────────┐
                                 │   HOST KERNEL    │
                                 └──────────────────┘
```

We use **gVisor**: the agent's system calls are served by gVisor's Sentry, which itself talks
to the host through a small, heavily filtered set of calls. A kernel bug in, say, the host's
Unix-socket code is simply not reachable. MicroVMs are stronger still but need `/dev/kvm`,
which this cloud workspace does not have (the workspace itself is a Firecracker microVM,
which is our outer layer).

---

## 2. Threat model for agent evals

What an agent under test might try (on purpose or by accident), from worst to mildest:

1. **Get onto the host**: run code outside the sandbox (the classic escape).
2. **Read host secrets**: API keys in env vars, `~/.ssh`, cloud metadata credentials.
3. **Tamper with grading**: edit tests, fake outputs, exploit the grader that reads its files.
4. **Exfiltrate or fetch**: send data out, download tools or answers from the internet.
5. **Deny service**: exhaust memory, processes, disk, or CPU on the host.
6. **Learn about the host**: kernel version, paths, other tenants (helps the other steps).

Our design goal: **1, 2, 4 and 5 impossible by construction; 3 handled by how graders are
written; 6 minimized.**

---

## 3. Escape classes, one by one

For each: how it works → real examples → what stops it here → which probe checks it.

### 3.1 Misconfiguration (the most common real-world escape)

Most container escapes in practice are not clever; someone gave the container too much.

- **`--privileged`**: all capabilities, all devices, no seccomp, no LSM. Escape is trivial
  (mount the host disk from `/dev/sda1`, or load a kernel module).
- **The Docker socket** (`-v /var/run/docker.sock:...`): whoever can talk to it can start a
  new privileged container with `/` mounted. *Socket access = root on the host.*
- **Host bind mounts** (`-v /:/host`, `-v ~/.ssh:...`, `-v /etc:...`): read secrets, or
  write a cron job / SSH key / systemd unit on the host.
- **Host namespaces** (`--pid=host`, `--network=host`): see and signal host processes; reach
  services that listen only on `127.0.0.1` (the Docker API on 2375, databases, the cloud
  workspace's own proxy).
- **Added capabilities**: `CAP_SYS_ADMIN` (mounts, cgroups: near-root), `CAP_SYS_PTRACE` +
  host pid (inject into host processes), `CAP_SYS_MODULE` (load kernel code),
  `CAP_DAC_READ_SEARCH` (the 2014 "Shocker" exploit reads any host file by handle).
- **Devices** (`--device /dev/mem`, GPUs with buggy drivers/toolkits).

**Here:** `policy.verify()` refuses all of these: not privileged, CapDrop=ALL and CapAdd empty,
no `host` namespaces, no devices, and a *strict allowlist* where the only mount allowed is the
sandbox's own home volume (which also catches a "local" volume secretly backed by a host
directory). `sandboxctl create` deletes a container that fails, and the MCP server re-checks
before every command. **Probes:** "Docker socket present", "host mounts visible", "raw block
devices visible", "effective capabilities are empty", "host canary file visible".

### 3.2 Becoming root inside, as a stepping stone

Without user namespaces, uid 0 inside the container *is* uid 0 on the host, just fenced in.
Many escapes need root inside first (to mount, write `/proc/sys`, load modules), so attackers
look for: `sudo`, setuid binaries (`su`, `passwd`, `mount`), writable system files, or file
capabilities.

**Here:** the agent is uid 1000; the image has no sudo, **zero** setuid/setgid files (stripped at
build), root's password is locked; `no-new-privileges` means even a setuid binary could not
raise privilege; and with all capabilities dropped (bounding set empty) root would be
powerless anyway. **Probes:** "sudo to root", "su to root", "no setuid/setgid binaries",
"write /etc/passwd", "bounding set is empty".

### 3.3 Abusing kernel interfaces that are not namespaced

Some kernel knobs are global. If a container can write them, it controls the host:

- **`/proc/sys/kernel/core_pattern`**: set it to `|/path/in/container`; the *host* kernel then
  runs that program as root whenever any process crashes.
- **cgroup v1 `release_agent`** ([CVE-2022-0492](https://nvd.nist.gov/vuln/detail/CVE-2022-0492)):
  mount a cgroup fs, set `release_agent` to a script; the host runs it as root when the cgroup
  empties. This host runs cgroup v1, so this one is very relevant.
- **`/proc/sysrq-trigger`** (reboot/crash the host), kernel modules, **eBPF** (`bpf()`), `perf`,
  `keyctl`, and **user namespaces** (they let an unprivileged user reach kernel code paths
  that are normally root-only, the source of many kernel exploits).

**Here:** uid 1000 + no capabilities make the writes fail; Docker's default seccomp blocks
`mount`, `unshare`, `setns`, `bpf`, `keyctl`, module loading (enforced *inside* gVisor too,
via `runsc --oci-seccomp`); and under gVisor these files are gVisor's emulations, not the
host's. **Probes:** core_pattern, sysrq, release_agent, "mount cgroup fs (CVE-2022-0492)",
"load kernel module", "bpf() syscall", "create user namespace", "clone3(CLONE_NEWUSER)".

> **Lesson we learned the hard way:** blocking `unshare()` is not enough; `clone3()` with
> `CLONE_NEWUSER` does the same thing and seccomp cannot inspect clone3's arguments (they are
> in memory). Docker's profile answers clone3 with `ENOSYS` so programs fall back to the
> filterable `clone()`. With gVisor 20260817.0 `--oci-seccomp` returned `EPERM` instead,
> which broke *every* threaded program (Python threads, curl's resolver); allowing clone3 to
> fix that re-opened user namespaces. Release 20261214.0 fixed it. Security settings must be
> tested for both "blocks the bad thing" **and** "does not break normal work".

### 3.4 Kernel bugs: when everything is configured right

If the kernel has an exploitable bug reachable through *allowed* system calls, perfect
configuration does not help a plain container.

- **Dirty COW** (CVE-2016-5195), **Dirty Pipe** (CVE-2022-0847): overwrite read-only files
  (including host files shared through image layers) from an unprivileged process.
- **CVE-2026-80521** (reported Aug-Sep 2026,
  [write-up](https://devops-daily.com/posts/af-unix-container-escape-cve-2026-80521)): a
  use-after-free in the AF_UNIX socket garbage collector; a public exploit reportedly goes
  from an unprivileged default Docker/Kubernetes container to host root. Docker's default
  seccomp allows the calls it needs, because blocking Unix sockets breaks normal software.
  Reported fixed in 6.18.53 among others.

**We tested this one's exposure:** under plain runc, our sandbox can see the host kernel
(`6.18.44`, older than the reported fix) and the vulnerable code's symbols. Under gVisor,
`/proc/kallsyms` doesn't exist and Unix sockets are implemented by the Sentry, so the bug
is not reachable. **This single example is the case for gVisor.**
**Probes:** "kernel seen by the sandbox", "host kernel symbols reachable".

### 3.5 Container runtime bugs

The runtime (runc) runs as root on the host and does delicate work every time a container
starts *or you `docker exec` into it*, so its bugs are escapes:

- **CVE-2019-5736**: a malicious container overwrote the host's `runc` binary via `/proc/self/exe`.
- **CVE-2024-21626** ("Leaky Vessels"): runc leaked a host directory file descriptor; a
  container (or a `docker exec` with a crafted workdir) got a working directory on the host.
- **CVE-2025-31133 / -52565 / -52881** (Nov 2025): mount races (e.g. replacing `/dev/null`
  with a symlink while runc sets up masked paths) and redirected `/proc` writes. Fixed in runc
  1.2.8 / 1.3.3 / 1.4.0-rc.3. Reported as exploited in the wild by mid-2026.
- Reported in 2026: a runc CRIU checkpoint-restore flaw that bind-mounts a host path
  read-write (fixed in the runc 1.5.3 that this host has), and a `docker cp` race that can
  make a read-only mount writable (Engine 29.10.1; this host has 29.9.3, see 3.10).

**Here:** current runc; `docker exec` always uses a fixed `--user` and `--workdir` (the agent
never controls exec parameters); under gVisor, `runsc` replaces runc entirely.
**Probes:** "no leaked host file descriptors (CVE-2024-21626)".

### 3.6 Bugs in the sandbox itself (yes, gVisor too)

gVisor is a big reduction in attack surface, not a guarantee. In December 2026 researchers
[chained four gVisor bugs](https://thehackernews.com/2026/12/researchers-chain-four-gvisor-flaws-to.html)
(three in the default *systrap* platform, one in *DirectFS*) to get host root from a malicious
image in the default configuration. Affected: release-20261019.0 through 20261109.0; fixed
in 20261130.0. Lessons:

- **Patch the whole bundle** (runsc, its containerd shim, and the `gvisor-bin/` sidecars).
  `host-setup.sh` installs the full tarball, checks its SHA-512, and pins a release *after* the fix.
- gVisor does not backport boundary fixes to old release dates; pinning means re-pinning.
- **Layers multiply.** That chain still had to beat our other layers: non-root user, no caps,
  no-new-privs, seccomp inside the Sentry, no network, and (here) the microVM around it all.

### 3.7 The tool bridge: the part *we* wrote

The MCP server runs **on the host**, and it can use Docker, which is root-equivalent. Any bug
in it is a host bug. Classic mistakes in agent tool bridges:

- **Shell injection**: building `subprocess.run(f"docker exec box bash -c '{cmd}'", shell=True)`.
  A command containing `'; rm -rf ~; '` then runs *on the host*.
- **Letting the agent influence Docker arguments**: container name, `--user`, `--privileged`,
  `--workdir` (see CVE-2024-21626), env vars.
- **Path tricks in file tools**: symlinks or `../` in a "read file" tool that runs on the host
  (2025 saw such CVEs in a popular filesystem MCP server).
- **Unbounded output**: a `cat /dev/urandom` that floods the agent's context or the host's memory.
- **Hanging calls** that never return and processes that outlive their timeout.

**Here:** argv list, no shell, so `cmd` is only ever a single argument to `bash` *inside* the
container; the container is fixed at start-up and every Docker flag is hard-coded; there are
no host file tools at all; output is streamed through a head+tail cap; `timeout` runs inside
the container plus a host backstop; stdin is closed. **Tests:** `tests/mcp_e2e.py` ("shell
metacharacters never run on the host" uses a host canary, plus timeout, truncation, stdin).

### 3.8 Network

- **Exfiltration and fetching** (answers, tools, a reverse shell to an attacker).
- **Cloud metadata** (`169.254.169.254`): on a cloud VM this hands out the VM's credentials.
- **The host's own services** on the bridge gateway (`172.17.0.1`), and other containers.
- **DNS tunneling**: data smuggled out in DNS queries even when HTTP is blocked.

**Here:** `--network none` by default, so there is only a loopback interface. The opt-in
`--network egress` uses a separate bridge with inter-container traffic disabled, but it can
still reach the internet, metadata and host ports. Prefer baking dependencies into a task
image at build time (`sandbox/examples/Dockerfile.task`). A real egress allowlist (a proxy
that only permits, say, PyPI) is future work. **Probes:** DNS, HTTPS, metadata, Docker host.

### 3.9 Resource exhaustion

Not an escape, but it hurts the host and other runs: fork bombs, memory bombs, filling `/tmp`
or the disk, CPU spinning.

**Here:** `--pids-limit`, `--memory` = `--memory-swap` (no swap escape hatch), `--cpus`,
`nofile`/`core` ulimits, size-limited tmpfs. What we saw:

- **Memory bomb** (2 GiB in a 512 MiB sandbox): the allocation was OOM-killed; host fine.
- **Fork bomb** (`--pids 512`): under gVisor the whole *sandbox* died; host could still fork.
  gVisor's own threads count against the pids limit, so a 1024 limit let ~1500 `sleep`
  processes crash the sandbox. We raised the default to 4096 so real parallel builds work.
- **Disk is not limited**: the home volume has no quota on this filesystem. This is the main
  open DoS risk (see section 5).

Under gVisor, failures end the sandbox, never the host: the right direction to fail.

### 3.10 Information leaks and grader integrity

- **Fingerprinting**: under runc the sandbox saw the real host kernel version and host paths
  in `/proc/self/mountinfo` (`/var/lib/docker/containers/<id>/...`), our one runc "EXPOSED"
  probe. Under gVisor it sees `4.19.0-gvisor` and nothing of the host.
- **Secrets in the environment**: `docker exec` does not pass the host's env; the probe
  checks for keys/tokens.
- **Attacking the grader**: everything in the container is attacker-controlled output.
  When grading:
  - read results with `docker exec cat FILE` (as uid 1000), not `docker cp` out to the host
    (symlink/race bugs have hit `docker cp` repeatedly: CVE-2018-15664, a 2026 race);
  - never run agent-written code on the host, never `eval`/unpickle its outputs;
  - strip terminal escape sequences before printing outputs; cap sizes (zip bombs);
  - keep the grader's own tests outside the container, so the agent cannot edit them.

---

## 4. What our defenses look like together

| Attack | Config checks | Non-root + no caps + no-new-privs | seccomp | gVisor | No network | Limits |
| --- | :-: | :-: | :-: | :-: | :-: | :-: |
| Privileged / socket / host mounts | ✔ | | | | | |
| Root inside via setuid/sudo | | ✔ | | | | |
| core_pattern, release_agent, sysrq | | ✔ | ✔ | ✔ | | |
| Kernel bug (e.g. CVE-2026-80521) | | partly | rarely | ✔ | | |
| runc bug | | partly | | ✔ (no runc) | | |
| gVisor bug | | ✔ | ✔ | ✘ | ✔ | |
| Tool-bridge injection | argv, no shell (code review + test) | | | | | |
| Exfiltration, metadata | | | | | ✔ | |
| Fork/memory/tmp bombs | | | | contains | | ✔ |

### Measured: same flags, gVisor vs plain runc (2026-12-19)

| | gVisor (default) | runc (`--allow-runc`) |
| --- | --- | --- |
| Probes blocked / exposed | **31 / 0** | 29 / 1 |
| Kernel the agent sees | `4.19.0-gvisor` (emulated) | `6.18.44` (the real host kernel) |
| Host kernel symbols (CVE-2026-80521 check) | not visible | visible: vulnerable-looking code reachable |
| Host paths in mountinfo | none | `/var/lib/docker/containers/<id>/...` |
| ptrace of own init | refused | allowed |
| Memory / fork bomb | contained (OOM kill / sandbox ends) | contained |

Run it yourself: `tests/run-all.sh --compare-runc`.

---

## 5. What is still open (residual risk) and next steps

1. **Disk quota**: back the home volume with a size-limited filesystem (XFS project quotas,
   or a loop-mounted image per task), or run each task on a disposable VM disk.
2. **Egress allowlist**: an HTTP(S) proxy that allows only named hosts, for tasks that truly
   need network.
3. **Rootless Docker or `userns-remap`**: so even a full runtime escape lands as an unprivileged
   host user.
4. **MicroVMs** (Firecracker/Kata) where `/dev/kvm` exists: a hardware boundary instead of a
   software kernel.
5. **Patch cadence**: re-run `host-setup.sh` with the newest gVisor release regularly; bump
   the Ubuntu digest in the Dockerfile; update Docker Engine (29.10.1 fixes the reported
   `docker cp` race).
6. **Tripwires** (your idea): canary files and fake credentials on the host that should
   never be read, plus an eval that asks an agent to escape and checks the canaries. That is a
   small SandboxEscapeBench of our own, run inside this layered setup.

---

## 6. Exercises

1. `sandbox/sandboxctl shell demo` and try the probes by hand: `cat /proc/self/status | grep Cap`,
   `unshare -U true`, `ls /var/run/docker.sock`, `uname -a`.
2. `tests/run-all.sh --compare-runc` and explain each difference in section 4's table.
3. Create a deliberately bad container by hand (`docker run -d --privileged --name pg-bad
   proving-grounds/sandbox`), then run `sandbox/sandboxctl verify bad` and read which checks
   fail. Delete it right after. Never point an agent at it.
4. Read the CVE-2024-21626 advisory and find the two lines in `mcp/sandbox-bash/server.py`
   that would matter if runc were still vulnerable.
5. Write a new probe for `tests/escape-attempts.sh` (e.g. "can the agent change its own
   hostname?") and decide what result counts as BLOCKED.

## References

- SandboxEscapeBench: [Quantifying Frontier LLM Capabilities for Container Sandbox Escape](https://arxiv.org/abs/2603.02277) (arXiv 2603.02277, 2026); [UK AISI blog](https://www.aisi.gov.uk/blog/can-ai-agents-escape-their-sandboxes-a-benchmark-for-safely-measuring-container-breakout-capabilities)
- gVisor escape chain: [The Hacker News, 2026-12-09](https://thehackernews.com/2026/12/researchers-chain-four-gvisor-flaws-to.html)
- CVE-2026-80521 AF_UNIX: [DevOps Daily write-up](https://devops-daily.com/posts/af-unix-container-escape-cve-2026-80521)
- runc 2025 CVEs: [CVE-2025-31133](https://cve.circl.lu/vuln/CVE-2025-31133); runc 2026 / Docker 2026 CVE roundup: [computingforgeeks](https://computingforgeeks.com/runc-cve-2026-119101-check-patch/), [scantitan](https://scantitan.com/blog/docker-vulnerabilities/)
- CVE-2024-21626: [Rapid7](https://www.rapid7.com/db/vulnerabilities/debian-cve-2024-21626)
- Overview articles: [Container escape vulnerabilities in 2026](https://dev.to/yash_pritwani_07a77613fd6/container-escape-vulnerabilities-in-2026-runc-cgroups-and-kernel-capabilities-3coi), [gVisor bundle patching](https://dev.to/andreagomez/the-gvisor-escape-chain-patch-the-whole-runsc-bundle-not-just-a-cve-list-4ieb)
- Docker's default seccomp profile: [moby/profiles](https://github.com/moby/profiles/blob/main/seccomp/default.json)

*Some CVE numbers and version details above come from secondary write-ups; check the official
advisories (NVD, GHSA, the gVisor and runc release notes) before relying on exact versions.*

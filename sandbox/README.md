# sandbox/

Everything needed to run a hardened, throwaway Linux box for an agent under test.

| File | Purpose |
| --- | --- |
| `host-setup.sh` | Start `dockerd`, install the gVisor bundle (SHA-512 checked), register `runsc` with `--oci-seccomp`, smoke-test it |
| `Dockerfile` | The base image `proving-grounds/sandbox:latest` (Ubuntu 24.04, ~210 MB compressed) |
| `policy.py` | The `docker run` flags a sandbox gets, and `verify()` that checks a running container against them |
| `sandboxctl` | CLI: `build`, `create`, `verify`, `activate`, `shell`, `list`, `destroy` |
| `examples/Dockerfile.task` | How to give a task heavier toolchains (Node, Rust, Python 3.13 + pandas) without giving the agent root |

## What the agent gets

- Ubuntu 24.04 as user `agent` (uid 1000), no sudo, no setuid binaries.
- gcc/make, Python 3.12 with venv and pip, `uv`, git, curl, jq, archive tools.
- A writable home (`/home/agent`, a Docker volume that outlives the container until
  `destroy`), plus `/tmp` (1 GiB) and `/var/tmp` (256 MiB) in memory. Everything else is read-only.
- No network, unless the sandbox was created with `--network egress`.

## The flags, and why

| Flag | Stops |
| --- | --- |
| `--runtime runsc` (gVisor) | The agent's system calls hit gVisor's user-space kernel, not the host kernel. Most kernel exploits stop working. |
| `--user 1000:1000` | Root-only tricks (mounts, devices, raw sockets, writing system files). |
| `--cap-drop ALL` | Even a root process inside would hold no capabilities. |
| `--security-opt no-new-privileges` | setuid binaries and file capabilities cannot raise privilege. |
| default seccomp (enforced inside gVisor via `--oci-seccomp`) | Dangerous syscalls: `mount`, `unshare`, `setns`, `bpf`, `keyctl`, `perf_event_open`, kernel module loading, ... |
| `--network none` | Data exfiltration, downloading tools, reaching the host or cloud metadata. |
| `--read-only` + home volume + tmpfs | Tampering with the image; keeps what changed easy to inspect. |
| `--memory` = `--memory-swap`, `--cpus`, `--pids-limit`, `--ulimit` | Starving the host (memory, CPU, fork bombs, open files, core dumps). |
| `--ipc private --cgroupns private`, no `host` namespaces | Seeing or touching host processes, IPC, cgroups. |
| No bind mounts at all (strict allowlist in `verify`) | Host files, and above all `/var/run/docker.sock` (= root on the host). |

`sandboxctl create` refuses to run without gVisor unless you pass `--allow-runc`, and deletes
any container that fails `verify` right after creation. The MCP server re-runs `verify`
before **every** command and refuses if anything drifted.

## Common commands

```bash
sandbox/sandboxctl build
sandbox/sandboxctl create t1                      # pg-t1, gVisor, no network
sandbox/sandboxctl create t2 --network egress     # opt-in internet (see the study doc's network section)
sandbox/sandboxctl create t3 --image proving-grounds/task-example --memory 8g --cpus 4
sandbox/sandboxctl verify t1
sandbox/sandboxctl activate t1                    # default container for the MCP server
sandbox/sandboxctl shell t1                       # look around as the agent would
sandbox/sandboxctl destroy t1                     # container + home volume
```

## Known limits

- **Disk**: the home volume has no size quota (overlayfs here has no project quotas). A
  runaway agent can fill the host disk. Put Docker's data root on its own partition, or
  watch `docker system df`.
- **Egress mode** gives the sandbox the same internet as the host, minus inter-container
  traffic. It can also reach the host's own ports on the bridge gateway. Use it only when a
  task needs it; prefer installing dependencies at build time (`examples/Dockerfile.task`).
- In a cloud workspace whose only way out is a local proxy, egress mode has no route out.

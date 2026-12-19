"""Hardening policy for proving-grounds sandbox containers.

One place that defines (a) the `docker run` flags a sandbox is created with and
(b) the checks that a running container still matches them. `sandboxctl` uses both;
the MCP server runs the checks before it will exec anything (fail closed).

Standard library only, so it can be imported from anywhere.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass, field

LABEL_ROLE = "dev.proving-grounds.role"
LABEL_TASK = "dev.proving-grounds.task"
ROLE = "agent-sandbox"
CONTAINER_PREFIX = "pg-"
DEFAULT_IMAGE = "proving-grounds/sandbox:latest"
AGENT_USER = "1000:1000"
AGENT_HOME = "/home/agent"
EGRESS_NETWORK = "pg-egress"

@dataclass
class SandboxSpec:
    task: str
    image: str = DEFAULT_IMAGE
    runtime: str = "runsc"
    network: str = "none"  # "none" or "egress"
    memory: str = "4g"
    cpus: str = "2"
    pids: int = 4096
    tmp_size: str = "1g"
    read_only_root: bool = True
    env: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return container_name(self.task)

    @property
    def home_volume(self) -> str:
        return f"{self.name}-home"


def container_name(task: str) -> str:
    if not task or not all(c.isalnum() or c in "-_." for c in task):
        raise ValueError(f"task name must be [A-Za-z0-9._-]+, got {task!r}")
    return task if task.startswith(CONTAINER_PREFIX) else CONTAINER_PREFIX + task


def docker_run_argv(spec: SandboxSpec) -> list[str]:
    """The full `docker run` argv for a hardened sandbox. No shell involved."""
    if spec.network not in ("none", "egress"):
        raise ValueError("network must be 'none' or 'egress'")
    argv = [
        "docker", "run", "--detach",
        "--name", spec.name,
        "--hostname", "sandbox",
        "--label", f"{LABEL_ROLE}={ROLE}",
        "--label", f"{LABEL_TASK}={spec.task}",
        # Isolation layer: gVisor user-space kernel (falls back only if asked).
        "--runtime", spec.runtime,
        # Identity and privilege.
        "--user", AGENT_USER,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges=true",
        # Docker's default seccomp profile stays on (we never pass seccomp=unconfined).
        # Namespaces: all private; never host.
        "--ipc", "private",
        "--cgroupns", "private",
        "--network", "none" if spec.network == "none" else EGRESS_NETWORK,
        # Resources.
        "--memory", spec.memory,
        "--memory-swap", spec.memory,  # no swap beyond the memory limit
        "--cpus", spec.cpus,
        "--pids-limit", str(spec.pids),
        "--ulimit", "nofile=4096:4096",
        "--ulimit", "core=0:0",
        # Filesystem.
        "--mount", f"type=volume,src={spec.home_volume},dst={AGENT_HOME}",
        "--tmpfs", f"/tmp:rw,nosuid,nodev,size={spec.tmp_size}",
        "--tmpfs", "/var/tmp:rw,nosuid,nodev,size=256m",
        # PID 1 that reaps zombies; fast stop.
        "--init",
        "--stop-timeout", "2",
    ]
    if spec.read_only_root:
        argv.append("--read-only")
    for k, v in spec.env.items():
        argv += ["--env", f"{k}={v}"]
    argv.append(spec.image)
    return argv


def docker_inspect(container: str) -> dict:
    out = subprocess.run(
        ["docker", "inspect", "--type", "container", container],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        raise LookupError(out.stderr.strip() or f"no such container: {container}")
    return json.loads(out.stdout)[0]


@dataclass
class Finding:
    ok: bool
    check: str
    detail: str = ""


def verify(
    info: dict, *, require_gvisor: bool = True, require_read_only_root: bool = False
) -> list[Finding]:
    """Check a `docker inspect` result against the policy."""
    hc = info.get("HostConfig", {}) or {}
    cfg = info.get("Config", {}) or {}
    labels = cfg.get("Labels") or {}
    sec_opts = [s.replace(":", "=") for s in (hc.get("SecurityOpt") or [])]
    cap_drop = [c.upper() for c in (hc.get("CapDrop") or [])]
    cap_add = hc.get("CapAdd") or []
    user = (cfg.get("User") or "").split(":")[0]
    mounts = info.get("Mounts") or []

    f: list[Finding] = []
    add = lambda ok, check, detail="": f.append(Finding(bool(ok), check, detail))  # noqa: E731

    add(labels.get(LABEL_ROLE) == ROLE, "is a proving-grounds sandbox", f"label {LABEL_ROLE}={labels.get(LABEL_ROLE)!r}")
    add(info.get("State", {}).get("Running"), "container is running")
    add(not hc.get("Privileged"), "not --privileged")
    add(user not in ("", "0", "root"), "runs as non-root user", f"User={cfg.get('User')!r}")
    add("ALL" in cap_drop, "drops ALL capabilities", f"CapDrop={cap_drop}")
    add(not cap_add, "adds no capabilities", f"CapAdd={cap_add}")
    add(any(s.startswith("no-new-privileges") and not s.endswith("false") for s in sec_opts),
        "no-new-privileges set", f"SecurityOpt={sec_opts}")
    add(not any(s in ("seccomp=unconfined", "apparmor=unconfined") for s in sec_opts),
        "seccomp/apparmor not unconfined")
    add(not any(s.startswith("label=disable") for s in sec_opts), "SELinux labels not disabled")
    for ns in ("NetworkMode", "PidMode", "IpcMode", "UTSMode", "UsernsMode", "CgroupnsMode"):
        add(hc.get(ns) != "host", f"{ns} is not host", f"{ns}={hc.get(ns)!r}")
    add(hc.get("NetworkMode") in ("none", EGRESS_NETWORK), "network is none or the pg-egress bridge",
        f"NetworkMode={hc.get('NetworkMode')!r}")
    add(not hc.get("Devices"), "no host devices passed through")
    add(not hc.get("DeviceCgroupRules"), "no extra device cgroup rules")
    # Strict allowlist: the only mount is the container's own named home volume
    # (tmpfs mounts live in HostConfig.Tmpfs, not here). This rules out bind mounts,
    # the Docker socket, and "local" volumes secretly backed by a host directory.
    expected_vol = f"{info.get('Name', '').lstrip('/')}-home"
    unexpected = [
        f"{m.get('Type')}:{m.get('Source') or m.get('Name')}->{m.get('Destination')}"
        for m in mounts
        if not (m.get("Type") == "volume" and m.get("Name") == expected_vol
                and m.get("Destination") == AGENT_HOME and m.get("Driver") == "local")
    ]
    add(not unexpected, "only mount is the sandbox's own home volume", ", ".join(unexpected))
    vol_opts = _volume_options(expected_vol) if any(m.get("Name") == expected_vol for m in mounts) else {}
    add(not vol_opts, "home volume is a plain local volume (no host-path driver options)", str(vol_opts))
    add(hc.get("Memory", 0) > 0, "memory limit set", f"Memory={hc.get('Memory')}")
    add((hc.get("PidsLimit") or 0) > 0, "pids limit set", f"PidsLimit={hc.get('PidsLimit')}")
    add((hc.get("NanoCpus") or 0) > 0 or (hc.get("CpuQuota") or 0) > 0, "cpu limit set")
    if require_read_only_root:
        add(hc.get("ReadonlyRootfs"), "root filesystem is read-only")
    if require_gvisor:
        add(hc.get("Runtime") == "runsc", "runs under gVisor (runsc)", f"Runtime={hc.get('Runtime')!r}")
    return f


def _volume_options(name: str) -> dict:
    out = subprocess.run(
        ["docker", "volume", "inspect", "--format", "{{json .Options}}", name],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0:
        return {"error": out.stderr.strip()}
    return json.loads(out.stdout or "null") or {}


def docker_available() -> bool:
    return shutil.which("docker") is not None

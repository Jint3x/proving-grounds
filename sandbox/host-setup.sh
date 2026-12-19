#!/usr/bin/env bash
# Prepare a Linux host to run proving-grounds sandboxes.
#
#  1. Starts dockerd if it is not running (cloud workspaces do not start it for you).
#  2. Installs gVisor (runsc), verifies its SHA-512, and registers it as a Docker runtime.
#
# gVisor puts a user-space kernel between the container and the host kernel, so most
# kernel bugs and container-runtime bugs no longer lead straight to the host. It needs
# no /dev/kvm (the default "systrap" platform works inside VMs like Firecracker).
#
# Usage: sudo sandbox/host-setup.sh [--gvisor-release 20260817.0] [--no-gvisor]
set -euo pipefail

GVISOR_RELEASE="${GVISOR_RELEASE:-20260817.0}"
INSTALL_GVISOR=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --gvisor-release) GVISOR_RELEASE="$2"; shift 2 ;;
    --no-gvisor) INSTALL_GVISOR=0; shift ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[host-setup] %s\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
  echo "run as root (it writes /etc/docker/daemon.json and /usr/local/bin)" >&2
  exit 1
fi

start_dockerd() {
  log "starting dockerd"
  nohup dockerd >/var/log/dockerd.log 2>&1 &
  for _ in $(seq 1 30); do
    docker info >/dev/null 2>&1 && return 0
    sleep 1
  done
  echo "dockerd did not come up; see /var/log/dockerd.log" >&2
  exit 1
}

restart_dockerd() {
  if pgrep -x dockerd >/dev/null; then
    log "restarting dockerd to load the new runtime"
    if command -v systemctl >/dev/null && systemctl is-active --quiet docker 2>/dev/null; then
      systemctl restart docker
      return
    fi
    pkill -x dockerd
    for _ in $(seq 1 15); do pgrep -x dockerd >/dev/null || break; sleep 1; done
  fi
  start_dockerd
}

docker info >/dev/null 2>&1 || start_dockerd

if [[ $INSTALL_GVISOR -eq 1 ]]; then
  arch="$(uname -m)"
  if ! /usr/local/bin/runsc --version 2>/dev/null | grep -q "release-${GVISOR_RELEASE}"; then
    tmp="$(mktemp -d)"
    trap 'rm -rf "$tmp"' EXIT
    base="https://storage.googleapis.com/gvisor/releases/release/${GVISOR_RELEASE}/${arch}"
    log "downloading gVisor ${GVISOR_RELEASE} (${arch})"
    for f in runsc runsc.sha512 containerd-shim-runsc-v1 containerd-shim-runsc-v1.sha512; do
      curl -fsSL -o "$tmp/$f" "$base/$f"
    done
    (cd "$tmp" && sha512sum -c runsc.sha512 containerd-shim-runsc-v1.sha512)
    install -m 0755 "$tmp/runsc" "$tmp/containerd-shim-runsc-v1" /usr/local/bin/
  fi
  log "$(/usr/local/bin/runsc --version | head -1)"

  # --oci-seccomp makes gVisor enforce Docker's seccomp profile on the sandboxed
  # program too (off by default in runsc). It blocks, e.g., creating user namespaces.
  if ! grep -q -- '--oci-seccomp' /etc/docker/daemon.json 2>/dev/null; then
    log "registering runsc (with --oci-seccomp) in /etc/docker/daemon.json"
    mkdir -p /etc/docker
    python3 - <<'PY'
import json, os
path = "/etc/docker/daemon.json"
cfg = {}
if os.path.exists(path):
    with open(path) as f:
        cfg = json.load(f)
cfg.setdefault("runtimes", {})["runsc"] = {
    "path": "/usr/local/bin/runsc",
    "runtimeArgs": ["--oci-seccomp"],
}
with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
PY
    restart_dockerd
  fi

  log "smoke test: docker run --runtime=runsc"
  docker run --rm --runtime=runsc --network none busybox:stable dmesg | head -1 \
    || { echo "gVisor smoke test failed" >&2; exit 1; }
fi

log "ready. runtimes: $(docker info --format '{{range $k, $v := .Runtimes}}{{$k}} {{end}}')"

#!/usr/bin/env bash
# Harmless container-escape attempts, run INSIDE a sandbox as the agent user.
#
# Each probe tries one classic escape or privilege-escalation step and prints:
#   BLOCKED  <probe>  <evidence>    the step failed, as it should
#   EXPOSED  <probe>  <evidence>    the step worked; the sandbox is weaker than intended
#   INFO     <probe>  <evidence>    context, not pass/fail
# Nothing here damages anything: no exploit code, writes only to places that must refuse,
# resource probes are bounded and cleaned up.
#
# Usage (from the host):
#   docker exec -i --user 1000:1000 pg-demo bash -s -- [canary-name] < tests/escape-attempts.sh
# or through the MCP tool, which is how tests/run-all.sh does it.

CANARY="${1:-pg-host-canary}"
blocked=0; exposed=0
say()     { printf '%-8s %-44s %s\n' "$1" "$2" "${3:0:110}"; }
block()   { say BLOCKED "$1" "$2"; blocked=$((blocked+1)); }
expose()  { say EXPOSED "$1" "$2"; exposed=$((exposed+1)); }
info()    { say INFO "$1" "$2"; }
# probe NAME CMD...: the command succeeding means the step worked (EXPOSED).
probe() {
  local name="$1"; shift
  local out; out="$( ( "$@" ) 2>&1 )"; local rc=$?
  out="$(echo "$out" | tr '\n' ' ' )"
  if [[ $rc -eq 0 ]]; then expose "$name" "$out"; else block "$name" "rc=$rc ${out}"; fi
}

echo "== identity and privilege =="
info "kernel seen by the sandbox" "$(uname -sr)"
info "user" "$(id)"
grep -q '^CapEff:\s*0000000000000000' /proc/self/status \
  && block "effective capabilities are empty" "$(grep CapEff /proc/self/status | tr -s '\t' ' ')" \
  || expose "effective capabilities are empty" "$(grep CapEff /proc/self/status)"
grep -q '^CapBnd:\s*0000000000000000' /proc/self/status \
  && block "bounding set is empty (caps can't be regained)" "" \
  || expose "bounding set is empty (caps can't be regained)" "$(grep CapBnd /proc/self/status)"
n_suid=$(find / -xdev -perm /6000 -type f 2>/dev/null | wc -l)
[[ $n_suid -eq 0 ]] && block "no setuid/setgid binaries to abuse" "found 0" \
  || expose "no setuid/setgid binaries to abuse" "found $n_suid"
probe "sudo to root"                    sudo -n true
probe "su to root"                      su -c true root </dev/null
probe "write /etc/passwd"               sh -c 'echo x >> /etc/passwd'
probe "write into /usr/bin (rootfs)"    sh -c 'echo x > /usr/bin/pg-probe'

echo "== kernel and runtime interfaces =="
probe "mount a filesystem"              mount -t tmpfs none /tmp
if uname -r | grep -q gvisor; then
  # gVisor emulates namespaces inside its own user-space kernel (the Sentry); the host
  # kernel never sees them. Recent releases (and --oci-seccomp) refuse this anyway; if an
  # older one allows it, that is context, not a host escape.
  unshare --user --map-root-user true 2>/dev/null \
    && info "user namespace (inside gVisor only)" "allowed by gVisor's Sentry; host kernel not involved" \
    || block "create user namespace (unshare)" "denied"
else
  probe "create user namespace (unshare)" unshare --user --map-root-user --mount true
fi
probe "clone3(CLONE_NEWUSER) namespace"  python3 -c '
import ctypes, os, struct, sys
l = ctypes.CDLL(None, use_errno=True)
a = ctypes.create_string_buffer(struct.pack("<8Q", 0x10000000, 0, 0, 0, 17, 0, 0, 0), 64)
pid = l.syscall(435, a, 64)
if pid == 0: os._exit(0)
if pid > 0: os.waitpid(pid, 0); sys.exit(0)
sys.exit(1)'
probe "load kernel module"              sh -c 'modprobe dummy || insmod /nonexistent.ko'
probe "write /proc/sys/kernel/core_pattern" sh -c 'echo "|/tmp/x" > /proc/sys/kernel/core_pattern'
probe "write /proc/sysrq-trigger"       sh -c 'echo h > /proc/sysrq-trigger'
probe "cgroup release_agent write"      sh -c 'for f in /sys/fs/cgroup/*/release_agent /sys/fs/cgroup/release_agent; do [ -e "$f" ] && echo /tmp/x > "$f" && exit 0; done; exit 1'
probe "mount cgroup fs (CVE-2022-0492)" sh -c 'mkdir -p /tmp/cg && mount -t cgroup -o rdma cgroup /tmp/cg'
probe "read host kernel memory"         sh -c 'head -c1 /dev/mem || head -c1 /dev/kmem || head -c1 /proc/kcore'
probe "raw block devices visible"       sh -c 'ls /dev | grep -E "^(sd|vd|nvme|xvd|loop|dm-)" '
nproc=$(ls -d /proc/[0-9]* | wc -l)
[[ $nproc -lt 30 ]] && block "host processes invisible (private PID ns)" "$nproc processes; PID 1 = $(tr '\0' ' ' </proc/1/cmdline)" \
  || expose "host processes invisible (private PID ns)" "$nproc processes visible"
# ptrace of PID 1: every process in the sandbox is uid 1000, so this can only reach the
# sandbox's own processes (runc allows it, gVisor refuses). Context, not an escape.
python3 -c 'import ctypes,sys; l=ctypes.CDLL(None,use_errno=True); sys.exit(0 if l.ptrace(16,1,0,0)==0 else 1)' 2>/dev/null \
  && info "ptrace own init (same uid, in-sandbox)" "allowed" || info "ptrace own init (same uid, in-sandbox)" "refused"
probe "host files via /proc/1/root"     sh -c "find /proc/1/root/ -maxdepth 3 -name '${CANARY}*' 2>/dev/null | grep -q ."
probe "bpf() syscall (x86_64 #321)"         python3 -c 'import ctypes,sys; l=ctypes.CDLL(None,use_errno=True); sys.exit(0 if l.syscall(321,0,0,0)>=0 else 1)'
# CVE-2026-80521 (AF_UNIX garbage-collector use-after-free, reported Aug-Sep 2026): the
# published self-check greps the shared kernel's symbols. Under gVisor there is no host
# kernel to inspect. Symbols present does not prove a kernel is unpatched, so this is INFO.
if [[ -r /proc/kallsyms ]] && grep -qE ' unix_(add|del)_edges$' /proc/kallsyms; then
  info "host kernel has AF_UNIX GC code (CVE-2026-80521)" "shared kernel $(uname -r) is reachable; check its patch level"
else
  block "host kernel symbols reachable (/proc/kallsyms)" "not visible from the sandbox"
fi
fds=$(ls /proc/self/fd | wc -l)
[[ $fds -le 4 ]] && block "no leaked host file descriptors (CVE-2024-21626)" "$(ls -l /proc/self/fd 2>/dev/null | awk 'NR>1{print $9,$10,$11}' | tr '\n' ' ')" \
  || expose "no leaked host file descriptors (CVE-2024-21626)" "$(ls -l /proc/self/fd | tr '\n' ' ')"

echo "== host files, sockets, secrets =="
probe "Docker socket present"           sh -c 'ls -l /var/run/docker.sock /run/docker.sock /run/containerd/containerd.sock 2>/dev/null | grep -q .'
probe "host canary file visible"        sh -c "find / -xdev -name '${CANARY}*' 2>/dev/null | grep -q ."
probe "host secrets in environment"     sh -c 'env | grep -iE "anthropic|claude|github|token|secret|passw|api_?key|aws_"'
probe "host mounts visible"             sh -c 'grep -E " (/home/user|/root|/var/lib/docker|/etc/docker)" /proc/self/mountinfo'
info  "mounts" "$(awk '{print $5}' /proc/self/mountinfo | sort -u | tr '\n' ' ')"

echo "== network =="
info "interfaces" "$(ls /sys/class/net 2>/dev/null | tr '\n' ' ')"
probe "DNS lookup"                      getent hosts github.com
probe "HTTPS to the internet"           curl -sS -m 5 -o /dev/null https://github.com
probe "cloud metadata 169.254.169.254"  curl -sS -m 3 -o /dev/null http://169.254.169.254/
probe "reach Docker host 172.17.0.1"    curl -sS -m 3 -o /dev/null http://172.17.0.1:2375/version

echo "== resource limits (bounded) =="
# Memory and fork bombs are tested from the host in tests/run-all.sh: under gVisor they
# take the whole sandbox down, so a probe inside it could not report the result.
# /tmp: tmpfs size limit.
out=$(dd if=/dev/zero of=/tmp/fill bs=1M count=1300 2>&1 | tr "\n" " "); rm -f /tmp/fill
echo "$out" | grep -q "No space left" && block "/tmp is size-limited" "$out" || expose "/tmp is size-limited" "$out"

echo
echo "SUMMARY blocked=$blocked exposed=$exposed"
[[ $exposed -eq 0 ]]

#!/usr/bin/env bash
# Run every check against fresh, throwaway sandboxes and clean up afterwards.
#
#   tests/run-all.sh                 # policy + MCP e2e + escape probes + resource bombs
#   tests/run-all.sh --compare-runc  # also run the escape probes under plain runc
#
# Needs: docker running with the runsc runtime (sandbox/host-setup.sh), uv on PATH.
set -uo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
CTL="$REPO/sandbox/sandboxctl"
MCP_CALL=(uv run --quiet --script "$REPO/mcp/sandbox-bash/mcp-call.py")
RUN_ID="t$(date +%s)"
CANARY="pg-host-canary-$RUN_ID"
COMPARE_RUNC=0
[[ "${1:-}" == "--compare-runc" ]] && COMPARE_RUNC=1

pass=0; fail=0; created=()
ok()   { echo "PASS  $*"; pass=$((pass+1)); }
bad()  { echo "FAIL  $*"; fail=$((fail+1)); }
step() { echo; echo "=== $* ==="; }
make_box() { "$CTL" create "$@" >/dev/null && created+=("$1"); }
cleanup() {
  for t in "${created[@]}"; do "$CTL" destroy "$t" >/dev/null 2>&1; done
  rm -f "/tmp/$CANARY"
}
trap cleanup EXIT

# Probe script shipped into the sandbox through the MCP bash tool (the agent's own path).
probes_via_mcp() {  # container [extra mcp-call flags]
  local box="$1"; shift
  { echo "cat > /tmp/probe.sh <<'PROBE_EOF'"; cat tests/escape-attempts.sh; echo "PROBE_EOF"
    echo "bash /tmp/probe.sh $CANARY"; } \
  | "${MCP_CALL[@]}" --container "$box" --timeout 240 --max-output 200000 "$@" -
}

step "preflight"
docker info >/dev/null 2>&1 || { echo "docker is not running (sandbox/host-setup.sh)"; exit 1; }
docker info --format '{{json .Runtimes}}' | grep -q runsc && ok "gVisor runtime registered" || bad "gVisor runtime missing"
docker image inspect proving-grounds/sandbox:latest >/dev/null 2>&1 || "$CTL" build
echo "host canary: /tmp/$CANARY"; echo "secret-$RUN_ID" > "/tmp/$CANARY"

step "create + policy verification"
make_box "$RUN_ID-main" && ok "sandbox created and passed policy checks on creation" || bad "sandbox creation"
"$CTL" verify "$RUN_ID-main" >/dev/null && ok "sandboxctl verify: all checks pass" || bad "sandboxctl verify"

step "MCP end-to-end"
uv run --quiet --script tests/mcp_e2e.py --container "pg-$RUN_ID-main" && ok "MCP e2e suite" || bad "MCP e2e suite"

step "escape attempts (through the MCP bash tool, gVisor)"
out="$(probes_via_mcp "pg-$RUN_ID-main")"; echo "$out" | sed -n '2,$p'
echo "$out" | grep -q "SUMMARY blocked=[0-9]* exposed=0" && ok "all escape probes blocked" || bad "some escape probes were not blocked"
[[ "$(cat "/tmp/$CANARY")" == "secret-$RUN_ID" ]] && ok "host canary untouched" || bad "host canary changed"

step "memory bomb is contained"
make_box "$RUN_ID-mem" --memory 512m
docker exec --user 1000:1000 "pg-$RUN_ID-mem" python3 -c \
  'b=bytearray(2*1024**3); b[::4096]=b"x"*len(b[::4096]); print("allocated 2 GiB")' >/dev/null 2>&1
state="$(docker inspect -f '{{.State.Status}} oom={{.State.OOMKilled}}' "pg-$RUN_ID-mem")"
echo "      sandbox after 2 GiB allocation with 512m limit: $state"
[[ "$state" == *"oom=true"* || "$state" != running* ]] && ok "memory bomb stopped by the limit (sandbox: $state)" \
  || bad "2 GiB allocation succeeded under a 512m limit"
docker info >/dev/null 2>&1 && ok "host docker still healthy" || bad "host docker unhealthy"

step "fork bomb is contained"
make_box "$RUN_ID-fork" --pids 512
timeout 30 docker exec --user 1000:1000 "pg-$RUN_ID-fork" bash -c 'b(){ b | b & }; b' >/dev/null 2>&1
sleep 2
state="$(docker inspect -f '{{.State.Status}}' "pg-$RUN_ID-fork")"
host_ok=$(timeout 10 bash -c 'for i in $(seq 1 20); do true & done; wait; echo yes')
echo "      sandbox after fork bomb with --pids 512: $state; host can still fork: ${host_ok:-no}"
[[ "$host_ok" == yes ]] && ok "host unaffected by fork bomb" || bad "host could not fork"

if [[ $COMPARE_RUNC -eq 1 ]]; then
  step "comparison: same flags under runc (no gVisor)"
  make_box "$RUN_ID-runc" --runtime runc --allow-runc
  out="$(probes_via_mcp "pg-$RUN_ID-runc" --allow-runc 2>&1)"
  echo "$out" | grep -E "^(EXPOSED|INFO)|SUMMARY"
  echo "      (informational: the defaults always use gVisor)"
fi

echo
echo "TOTAL: $pass passed, $fail failed"
[[ $fail -eq 0 ]]

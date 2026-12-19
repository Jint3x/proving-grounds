#!/usr/bin/env bash
# Install the proving-grounds agents into Claude Code, with absolute paths baked in,
# so they work no matter which folder Claude Code is started from.
#
#   agents/install.sh            # -> ~/.claude/agents/ (all your projects)
#   agents/install.sh DIR        # -> DIR/.claude/agents/ (one project)
#
# Claude Code watches these folders, so a running session picks the agents up within
# seconds. Inline MCP servers from a project's .claude/agents/ load only once that
# folder is trusted.
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
DEST="${1:+$1/.claude/agents}"
DEST="${DEST:-$HOME/.claude/agents}"
mkdir -p "$DEST"
for f in "$REPO"/agents/*.md; do
  [[ "$(basename "$f")" == README.md ]] && continue
  sed "s#\"mcp/sandbox-bash/server.py\"#\"$REPO/mcp/sandbox-bash/server.py\"#" "$f" > "$DEST/$(basename "$f")"
  echo "installed $(basename "$f") -> $DEST"
done

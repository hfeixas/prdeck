#!/usr/bin/env bash
# Set up prdeck for Claude Code on this machine:
#   1. link the prdeck command onto PATH
#   2. add the PostToolUse hook that registers PRs opened with `gh pr create`
#   3. add the agent instructions to the user's CLAUDE.md
# Safe to run again: each step checks whether it is already done and leaves it alone if so.
#
#   PRDECK_BIN=~/bin ./install.sh      put the link somewhere else (default ~/.local/bin)
#   CLAUDE_CONFIG_DIR=...              Claude Code's config folder (default ~/.claude)
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
BIN="${PRDECK_BIN:-$HOME/.local/bin}"
CLAUDE_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
SETTINGS="$CLAUDE_DIR/settings.json"
CLAUDE_MD="$CLAUDE_DIR/CLAUDE.md"

warn() { printf 'warning: %s\n' "$*" >&2; }

# 0. What it needs.
for tool in python3 gh uv; do
  command -v "$tool" >/dev/null || { printf 'prdeck needs %s on PATH\n' "$tool" >&2; exit 1; }
done
command -v rex >/dev/null || warn "rex not found: the deck runs, but 'prdeck pane' and the Agent button need Rex"
gh auth status >/dev/null 2>&1 || warn "gh is not signed in: run 'gh auth login' before using the deck"

# 1. The command.
mkdir -p "$BIN" "$DIR/state"
if [ "$(readlink "$BIN/prdeck" 2>/dev/null)" = "$DIR/prdeck" ]; then
  echo "command: already linked ($BIN/prdeck)"
elif [ -e "$BIN/prdeck" ] && [ ! -L "$BIN/prdeck" ]; then
  printf '%s exists and is not a link; move it away and run this again\n' "$BIN/prdeck" >&2
  exit 1
else
  ln -sfn "$DIR/prdeck" "$BIN/prdeck"
  echo "command: linked $BIN/prdeck -> $DIR/prdeck"
fi
case ":$PATH:" in
  *":$BIN:"*) ;;
  *) warn "$BIN is not on PATH; agents won't find prdeck until it is" ;;
esac

# 2. The hook (merged into settings.json; a backup is kept when the file changes).
python3 - "$SETTINGS" "$BIN/prdeck" <<'PY'
import json, os, shlex, shutil, sys, time

path, exe = sys.argv[1], sys.argv[2]
data = {}
if os.path.exists(path):
    try:
        with open(path) as fh:
            data = json.load(fh)
    except json.JSONDecodeError as e:
        sys.exit(f"{path} is not valid JSON ({e}); fix it and run this again")
post = data.setdefault("hooks", {}).setdefault("PostToolUse", [])
if any("prdeck" in (h.get("command") or "") and " hook" in (h.get("command") or "")
       for entry in post for h in entry.get("hooks", [])):
    print(f"hook: already in {path}")
    sys.exit(0)
post.append({
    "matcher": "Bash|mcp__.*create_pull_request.*",
    "hooks": [{"type": "command", "command": f"{shlex.quote(exe)} hook 2>/dev/null || true", "timeout": 15}],
})
os.makedirs(os.path.dirname(path), exist_ok=True)
if os.path.exists(path):
    backup = f"{path}.bak-prdeck-{time.strftime('%Y%m%d-%H%M%S')}"
    shutil.copy2(path, backup)
    print(f"hook: backed up {path} to {backup}")
tmp = f"{path}.tmp-prdeck"
with open(tmp, "w") as fh:
    json.dump(data, fh, indent=2)
    fh.write("\n")
os.replace(tmp, path)
print(f"hook: added to {path}")
PY

# 3. The instructions agents read.
if [ -f "$CLAUDE_MD" ] && grep -q 'prdeck ready' "$CLAUDE_MD"; then
  echo "instructions: already in $CLAUDE_MD"
else
  mkdir -p "$CLAUDE_DIR"
  { [ -s "$CLAUDE_MD" ] && printf '\n'; cat "$DIR/agent-instructions.md"; } >> "$CLAUDE_MD"
  echo "instructions: added to $CLAUDE_MD"
fi

echo
echo "Done. Open the deck in Rex with: prdeck pane   (or run it in any terminal with: prdeck ui)"
echo "Claude Code sessions that are already running pick up the hook; they read CLAUDE.md when they start."

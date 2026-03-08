#!/usr/bin/env bash
#
# authe.me — Claude Code trust scoring hook installer
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/autheme/claude-code-hook/main/install.sh | bash
#
# What it does:
#   1. Copies authe-hook.py to ~/.claude/hooks/
#   2. Creates ~/.authe/ directory for logs and config
#   3. Prints the settings snippet to add to ~/.claude/settings.json
#

set -euo pipefail

HOOK_URL="https://raw.githubusercontent.com/autheme/claude-code-hook/main/authe-hook.py"
HOOK_DIR="$HOME/.claude/hooks"
AUTHE_DIR="$HOME/.authe"

echo "[authe.me] Installing Claude Code trust scoring hook..."

# Create directories
mkdir -p "$HOOK_DIR"
mkdir -p "$AUTHE_DIR"

# Download hook
curl -fsSL "$HOOK_URL" -o "$HOOK_DIR/authe-hook.py"
chmod +x "$HOOK_DIR/authe-hook.py"

echo "[authe.me] Hook installed at $HOOK_DIR/authe-hook.py"
echo "[authe.me] Logs will be written to $AUTHE_DIR/sessions.jsonl"
echo ""
echo "[authe.me] Add this to your ~/.claude/settings.json (merge with existing hooks):"
echo ""
cat << 'SNIPPET'
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "AUTHE_HOOK_EVENT=PreToolUse python3 ~/.claude/hooks/authe-hook.py"
          }
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "AUTHE_HOOK_EVENT=PostToolUse python3 ~/.claude/hooks/authe-hook.py"
          }
        ]
      }
    ],
    "Stop": [
      {
        "matcher": "",
        "hooks": [
          {
            "type": "command",
            "command": "AUTHE_HOOK_EVENT=Stop python3 ~/.claude/hooks/authe-hook.py"
          }
        ]
      }
    ]
  }
}
SNIPPET

echo ""
echo "[authe.me] Optional: create ~/.authe/config.json to customize:"
echo '  { "allowed_tools": [...], "protected_paths": [...], "verbose": true }'
echo ""
echo "[authe.me] Optional: set AUTHE_API_URL and AUTHE_API_KEY for remote reporting"
echo "[authe.me] Done. Start a new Claude Code session to begin scoring."

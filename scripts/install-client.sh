#!/usr/bin/env bash
# Set up crunch for one engineer: bridge CLI, MCP server in Claude Code, the skill and its opt-in hook.
#   ./scripts/install-client.sh http://gpu-box:8080 crk-yourkey
set -euo pipefail
URL="${1:?usage: install-client.sh <server-url> <key>}"
KEY="${2:?usage: install-client.sh <server-url> <key>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"

# 1. Bridge CLI (editable: `git pull` in this repo updates it).
uv tool install --force --editable "$ROOT/bridge"

# 2. Credentials (kept out of Claude Code's config).
CFG="${XDG_CONFIG_HOME:-$HOME/.config}/crunch"
mkdir -p "$CFG"
printf 'url = "%s"\nkey = "%s"\n' "$URL" "$KEY" > "$CFG/config.toml"
if [ -n "${CRUNCH_UPDATE_URL:-}" ]; then
  printf 'update_url = "%s"\n' "$CRUNCH_UPDATE_URL" >> "$CFG/config.toml"
fi
chmod 600 "$CFG/config.toml"

# 3. MCP server for Claude Code (CLI and desktop app), available in every project.
claude mcp remove -s user crunch >/dev/null 2>&1 || true
claude mcp add -s user crunch -- "$(command -v crunch || echo "$HOME/.local/bin/crunch")" mcp

# 4. Skill (symlinked so repo updates apply).
mkdir -p "$HOME/.claude/skills"
ln -sfn "$ROOT/skill/crunch" "$HOME/.claude/skills/crunch"

# 5. SessionStart hook: tells Claude when a repo has opted in with `crunch enable`.
crunch install-hook

# 6. Worktree preference: new worktree per task, or work in the branch the session is already on.
#    Override per repo later with `crunch worktree on|off`. CRUNCH_WORKTREE=on|off skips the prompt.
ANS="${CRUNCH_WORKTREE:-}"
if [ -z "$ANS" ] && [ -t 0 ]; then
  read -r -p "Should crunch always work in a new git worktree? [Y/n] " REPLY
  case "$REPLY" in [nN]*) ANS=off ;; *) ANS=on ;; esac
fi
crunch worktree "${ANS:-on}" --all-repos

# 7. Shell completions for the shell in $SHELL (bash, zsh or fish). `crunch upgrade` keeps them current.
#    CRUNCH_COMPLETIONS=0 skips this.
if [ "${CRUNCH_COMPLETIONS:-1}" != 0 ]; then
  crunch completions --install || echo "Skipped shell completions; run \`crunch completions --install\` later."
fi

crunch doctor || true
echo "Done. Restart Claude Code. crunch is off by default: run \`crunch enable\` in the root of each repo"
echo "where you want it, or ask Claude to use crunch in a session."

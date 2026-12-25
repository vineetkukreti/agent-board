#!/usr/bin/env bash
# track_agent.sh — Claude Code hook that tracks Agent tool calls as tickets.
#
# Only a launcher, so that commands already in settings.json keep working. The
# logic is in track_agent.py: hook events carry untrusted text (prompts, agent
# output), and that must never be pasted into shell or Python source.
#
# Never exits non-zero — must not block Claude Code.

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# -I: ignore PYTHONPATH and the current directory, which is the user's project.
python3 -I "$HOOK_DIR/track_agent.py" >/dev/null 2>&1
exit 0

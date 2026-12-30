---
name: spend
description: Show this session's spend breakdown (last prompt, main thread, each sub-agent, session total)
allowed-tools: [Bash]
disable-model-invocation: true
---

# spend

Run: `python3 "${CLAUDE_PLUGIN_ROOT}/skills/spend/spend.py" "${CLAUDE_SESSION_ID}"`

Print the script's output to the user verbatim, in a code block. Add nothing else.

How the session is found: Claude Code substitutes `${CLAUDE_SESSION_ID}` with the current session id, and the script reads `~/.claude/token-usage/sessions/<id>.json`. If the id arrives empty or unsubstituted, the script falls back to the most recently updated session file for the current project (cwd basename, worktrees resolved to the parent project).

A running agent's spend is only what the recorder has seen so far; it is marked `so far`.

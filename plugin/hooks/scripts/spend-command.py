#!/usr/bin/env python3
"""UserPromptSubmit hook for the spend command, for Claude Code and Codex.

Usage: spend-command.py <claude|codex>, with the hook payload on stdin.

A prompt that is exactly the command is blocked and the session's spend
breakdown is shown to the user. The command with any other text is blocked
with a warning. Every other prompt passes through with no output. A blocked
prompt never reaches the model, so the command costs nothing and adds nothing
to the context window.
"""
import json
import re
import sys
from pathlib import Path

HOSTS = {
    # host: (config dir, typed forms of the command, form shown in messages,
    #        whether the host invokes the command anywhere in a prompt)
    # Claude Code runs a /command only at the start of a prompt; Codex expands
    # a $skill mention wherever it appears.
    "claude": (".claude", ("/spend", "/claude-assistant:spend"), "/spend", False),
    "codex":  (".codex", ("$spend", "$codex-assistant:spend"), "$spend", True),
}


def usd(value) -> str:
    return f"${float(value or 0):.2f}"


def render(doc: dict) -> str:
    lines = [
        f"Session {doc.get('session_id')} ({doc.get('project') or '?'})",
        f"Last prompt  {usd(doc.get('prompt_spend'))}",
        f"Main thread  {usd(doc.get('main_spend'))}",
    ]
    agents = doc.get("agents") or []
    if agents:
        lines.append(f"Agents ({len(agents)})".ljust(13) + usd(doc.get("agents_spend")))
        rows = []
        for a in agents:
            status = a.get("status") or "running"
            spend = usd(a.get("spend")) + (" so far" if status == "running" else "")
            rows.append([a.get("agent_type") or "agent", a.get("description") or "",
                         a.get("model") or "?", status, spend])
        widths = [max(len(r[i]) for r in rows) for i in range(4)]
        for r in rows:
            lines.append("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[4])
    lines.append(f"Session      {usd(doc.get('session_spend'))}")
    return "\n".join(lines)


def classify(prompt: str, forms, anywhere: bool):
    """'bare', 'extra' or None, for the prompt against the command's typed forms."""
    text = prompt.strip()
    if text in forms:
        return "bare"
    for form in forms:
        if re.match(re.escape(form) + r"\s", text):
            return "extra"
        if anywhere and re.search(r"(?<![\w$/:-])" + re.escape(form) + r"(?![\w:-])", text):
            return "extra"
    return None


def read_session(config_dir: str, session_id: str):
    """The host's session file for this session, or None if there isn't one."""
    if not session_id or "/" in session_id or session_id.startswith("."):
        return None
    path = Path.home() / config_dir / "token-usage" / "sessions" / f"{session_id}.json"
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def main(argv) -> int:
    if not argv or argv[0] not in HOSTS:
        return 0
    config_dir, forms, shown, anywhere = HOSTS[argv[0]]
    data = json.loads(sys.stdin.read() or "{}")
    kind = classify(data.get("prompt") or "", forms, anywhere)
    if kind is None:
        return 0
    if kind == "extra":
        reason = f"{shown} takes no instructions. Type {shown} on its own."
    else:
        doc = read_session(config_dir, data.get("session_id") or "")
        reason = render(doc) if doc else "No spend recorded yet for this session."
    out = {"decision": "block", "reason": reason}
    if argv[0] == "claude":
        # Claude Code otherwise ends the block message with the typed prompt.
        out["hookSpecificOutput"] = {
            "hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True,
        }
    print(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

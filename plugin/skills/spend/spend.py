#!/usr/bin/env python3
"""Print the spend breakdown for one Claude Code session from its session file."""
import json
import os
import sys
from pathlib import Path

SESSIONS_DIR = Path.home() / ".claude" / "token-usage" / "sessions"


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
        rows = [
            [a.get("agent_type") or "agent", a.get("description") or "",
             a.get("model") or "?", a.get("status") or "running",
             usd(a.get("spend")) + (" so far" if (a.get("status") or "running") == "running" else "")]
            for a in agents
        ]
        widths = [max(len(r[i]) for r in rows) for i in range(4)]
        for r in rows:
            lines.append("  " + "  ".join(c.ljust(w) for c, w in zip(r, widths)) + "  " + r[4])
    lines.append(f"Session      {usd(doc.get('session_spend'))}")
    return "\n".join(lines) + "\n"


def current_project() -> str:
    """Basename of cwd, with worktree paths resolved to the parent project (as the recorder does)."""
    cwd = os.getcwd()
    if "/.claude/worktrees/" in cwd:
        cwd = cwd[:cwd.index("/.claude/worktrees/")]
    return Path(cwd).name


def latest_for_project(project: str):
    """The most recently updated session file recorded for this project, or None."""
    best = None
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            doc = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if doc.get("project") == project and (best is None or doc.get("updated", "") > best.get("updated", "")):
            best = doc
    return best


def main(argv) -> int:
    session_id = argv[0] if argv else ""
    # An unsubstituted "${CLAUDE_SESSION_ID}" means Claude Code did not pass the id.
    if session_id and not session_id.startswith("$"):
        path = SESSIONS_DIR / f"{session_id}.json"
        if not path.exists():
            print(f"No spend recorded yet for session {session_id}.")
            return 0
        doc = json.loads(path.read_text())
    else:
        project = current_project()
        doc = latest_for_project(project)
        if doc is None:
            print(f"No spend recorded yet for project {project}.")
            return 0
    sys.stdout.write(render(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

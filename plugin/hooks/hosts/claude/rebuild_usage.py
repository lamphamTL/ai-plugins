"""Recompute historical Claude usage entries from transcripts, one count per API message."""
from collections import defaultdict
from pathlib import Path

from .compute_spend import compute_spend
from .prepare_data_source import read_transcript_messages

PROJECTS_DIR = Path.home() / ".claude/projects"
TOKEN_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")


def find_transcript(session_id: str, agent_id, projects_dir: Path = PROJECTS_DIR):
    """Locate the transcript a usage entry was computed from, or None."""
    if agent_id:
        patterns = (f"*/{session_id}/subagents/agent-{agent_id}.jsonl",
                    f"*/subagents/agent-{agent_id}.jsonl")
    else:
        patterns = (f"*/{session_id}.jsonl",)
    for pattern in patterns:
        for p in projects_dir.glob(pattern):
            return p
    return None


def rebuild(entries: list, find=find_transcript) -> dict:
    """Rewrite `tokens` and `cost_usd` of `entries` in place; return a summary.

    Each deduplicated transcript message goes to the first entry of its
    (session, agent) whose Stop `ts` is at or after the message timestamp.
    Groups without a transcript are left untouched.
    """
    groups = defaultdict(list)
    for e in entries:
        groups[(e.get("session_id"), e.get("agent_id"))].append(e)

    old_usd = sum(e.get("cost_usd", 0) for e in entries)
    rebuilt = kept = 0
    for (session_id, agent_id), group in groups.items():
        transcript = find(session_id, agent_id) if session_id else None
        if not transcript:
            kept += len(group)
            continue
        messages, _ = read_transcript_messages(str(transcript))
        group.sort(key=lambda e: e["ts"])
        sums = [dict.fromkeys(TOKEN_FIELDS, 0) for _ in group]
        for m in messages.values():
            ts = (m["ts"] or "")[:19]
            idx = next((i for i, e in enumerate(group) if e["ts"][:19] >= ts), None)
            if idx is None:
                continue  # after the last recorded Stop: not yet logged
            for k in TOKEN_FIELDS:
                sums[idx][k] += m["tokens"][k]
        for e, tokens in zip(group, sums):
            e["tokens"] = tokens
            e["cost_usd"] = compute_spend(e.get("model"), tokens)["cost_usd"]
        rebuilt += len(group)

    return {
        "rebuilt": rebuilt,
        "kept":    kept,
        "old_usd": round(old_usd, 6),
        "new_usd": round(sum(e.get("cost_usd", 0) for e in entries), 6),
    }

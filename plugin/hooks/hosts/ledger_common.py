"""Host-neutral pieces of the per-message spend ledger.

Both hosts record each API message once, under an exclusive lock, and keep
per-session running totals. A message only needs `agent_id` (None for the
main thread), `model`, `ts`, `prompt_id` and `cost`.
See docs/adr/adr-spend-recording.md.
"""
import fcntl
import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


@contextmanager
def locked(lock_file: Path):
    """Hold an exclusive lock for a whole read-record-write cycle."""
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_file, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_ts(ts: str) -> str:
    """Normalise a transcript timestamp to whole-second UTC."""
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return now_iso()


PRUNE_AFTER = 7 * 86400  # seconds


def parse_ts(ts):
    """Epoch seconds for an ISO timestamp, or None if it isn't one."""
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def after_seen_until(sess: dict, messages):
    """Messages newer than a pruned session's `seen_until`.

    Messages without a usable time count as recorded. Sessions that were
    never pruned keep every message.
    """
    until = parse_ts(sess.get("seen_until"))
    if until is None:
        return list(messages)
    return [m for m in messages if (parse_ts(m.ts) or 0.0) > until]


def prune_sessions(state: dict, cutoff: float, locate) -> None:
    """Keep state from growing with every session ever seen.

    `locate(session_id, sess)` returns None when the session's main transcript
    is gone (it can't be resumed, so it is dropped), else `(mtime, scan)`:
    the latest change to any of its transcripts and a function returning all
    its messages. A session idle since `cutoff` swaps its `seen` keys for
    `seen_until`, the latest recorded message time. Transcripts are
    append-only, so on resume everything up to that time is already recorded;
    the running totals are kept so the resumed session continues them. If no
    recorded message has a usable time, `seen` is kept: a `seen_until` of
    zero would re-record everything on resume.
    """
    for session_id, sess in list(state["sessions"].items()):
        found = locate(session_id, sess)
        if found is None:
            del state["sessions"][session_id]
            continue
        mtime, scan = found
        if not sess.get("seen") or mtime >= cutoff:
            continue
        seen = set(sess["seen"])
        times = [parse_ts(m.ts) for m in scan() if m.key in seen]
        times = [t for t in times + [parse_ts(sess.get("seen_until"))] if t is not None]
        if not times:
            continue
        sess["seen_until"] = datetime.fromtimestamp(max(times), timezone.utc).isoformat()
        sess["seen"] = []


def text(value) -> str:
    """A transcript field that should be a string; anything else reads as ''."""
    return value if isinstance(value, str) else ""


def count(value) -> int:
    """A transcript token count; anything but a non-negative int reads as 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def commit(state_json: Path, state: dict, usage_jsonl: Path, entries) -> None:
    """Save state, then append its entries to the log.

    State goes first: if the hook dies in between, those entries are lost
    rather than logged twice by the next hook, which would see them as unseen.
    """
    write_json_atomic(state_json, state)
    if entries:
        with open(usage_jsonl, "a", encoding="utf-8") as f:
            for entry in entries:
                f.write(json.dumps(entry) + "\n")


def write_json_atomic(path: Path, doc) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


def apply(sess: dict, m) -> None:
    """Add one message to the session's running totals."""
    cost = m.cost
    if m.agent_id is None:
        sess["main_spend"] += cost
        if m.prompt_id != sess["prompt_id"]:
            sess["prompt_id"], sess["prompt_spend"] = m.prompt_id, 0.0
        sess["prompt_spend"] += cost
        return
    agent = sess["agents"].setdefault(m.agent_id, {"spend": 0.0})
    agent["spend"] += cost
    agent["model"] = m.model


def totals(sess: dict) -> dict:
    agents_spend = sum(a["spend"] for a in sess["agents"].values())
    return {
        "session_spend": round(sess["main_spend"] + agents_spend, 6),
        "agents_spend":  round(agents_spend, 6),
        "agent_count":   sum(1 for a in sess["agents"].values() if a["spend"] > 0),
    }


def group(messages):
    """One group per (agent, model, UTC day), ordered by last message time."""
    groups = {}
    for m in messages:
        groups.setdefault((m.agent_id, m.model, m.ts[:10]), []).append(m)
    return sorted(groups.values(), key=lambda g: max(x.ts for x in g))


def apply_in_order(sess: dict, messages):
    """Apply new messages to the running totals in time order, then group them.

    Returns (group, its last message, running totals right after it) per
    group, in group order. Applying group by group would interleave prompts
    and reset `prompt_spend` wrongly when groups overlap in time.
    """
    order = sorted(messages, key=lambda m: m.ts)
    pos = {id(m): i for i, m in enumerate(order)}
    groups = group(messages)
    last_at = {max(pos[id(m)] for m in g): gi for gi, g in enumerate(groups)}
    snaps = {}
    for i, m in enumerate(order):
        apply(sess, m)
        if i in last_at:
            snaps[last_at[i]] = (order[i], totals(sess))
    return [(g, *snaps[gi]) for gi, g in enumerate(groups)]


def write_session_file(sessions_dir: Path, session_id: str, sess: dict) -> None:
    """Mirror the session's latest totals into `<sessions_dir>/<session_id>.json`.

    Both hosts write the same shape; agent rows need `agent_type`,
    `description`, `model`, `status` and `spend`.
    """
    sessions_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "session_id":   session_id,
        "project":      sess.get("project"),
        "updated":      now_iso(),
        "prompt_id":    sess["prompt_id"],
        "prompt_spend": round(sess["prompt_spend"], 6),
        "main_spend":   round(sess["main_spend"], 6),
        **totals(sess),
        "agents": [
            {
                "agent_id":    agent_id,
                "agent_type":  a.get("agent_type"),
                "description": a.get("description"),
                "model":       a.get("model"),
                "status":      a.get("status", "running"),
                "spend":       round(a["spend"], 6),
            }
            for agent_id, a in sess["agents"].items() if a["spend"] > 0
        ],
    }
    write_json_atomic(sessions_dir / f"{session_id}.json", doc)


def prune_session_files(sessions_dir: Path, cutoff: float) -> None:
    """Delete session files last written before `cutoff` (epoch seconds)."""
    for path in sessions_dir.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass

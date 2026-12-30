"""Per-message spend ledger for Claude Code.

Every recording hook scans all of a session's transcripts (main thread plus
every sub-agent) and records each API message not seen before, keyed on
`message.id` + `requestId`. The read-record-write cycle runs under an
exclusive lock on the state file, so parallel hooks can't double-count.
See docs/adr/adr-spend-recording.md.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .compute_spend import compute_spend
from .model_pricing import COMPACTION_DIR, STATE_JSON, USAGE_DIR, USAGE_JSONL

STATE_VERSION = 2
SESSIONS_DIR = USAGE_DIR / "sessions"
LOCK_FILE = USAGE_DIR / "state.lock"
LAST_TURN_JSON = USAGE_DIR / "last-turn.json"
TOKEN_FIELDS = ("input", "output", "cache_write_5m", "cache_write_1h", "cache_read")
# Claude Code can fire Stop before the final message reaches the transcript.
RETRY_DELAYS = (0.1, 0.15, 0.2, 0.25)


# --- transcripts -------------------------------------------------------------

def _derive_project(cwd: str) -> str:
    """Return project name from Claude hook cwd, normalizing worktree paths."""
    if not cwd:
        cwd = str(Path.cwd())
    if "/.claude/worktrees/" in cwd:
        cwd = cwd[:cwd.index("/.claude/worktrees/")]
    return Path(cwd).name or "unknown"


def _record_compaction(session_id: str, ctx_tokens: int) -> None:
    """Persist latest compaction token counts and result when pre-state exists."""
    COMPACTION_DIR.mkdir(parents=True, exist_ok=True)
    (COMPACTION_DIR / "last-stop.json").write_text(
        json.dumps({"session_id": session_id, "context_tokens": ctx_tokens})
    )
    pre_file = COMPACTION_DIR / "pre.json"
    if pre_file.exists():
        try:
            pre = json.loads(pre_file.read_text())
            if pre.get("session_id") == session_id:
                tokens_before = pre.get("tokens_before", 0)
                (COMPACTION_DIR / "result.json").write_text(json.dumps({
                    "session_id":    session_id,
                    "tokens_before": tokens_before,
                    "tokens_after":  ctx_tokens,
                    "reduced":       tokens_before - ctx_tokens,
                }))
                pre_file.unlink()
        except Exception:
            pass


def _usage_tokens(usage: dict) -> dict:
    """Normalize one API usage block into the token fields we bill."""
    cc = usage.get("cache_creation") or {}
    if cc:
        write_5m = cc.get("ephemeral_5m_input_tokens", 0)
        write_1h = cc.get("ephemeral_1h_input_tokens", 0)
    else:
        # Legacy transcript without per-TTL breakdown — treat as 5m
        write_5m = usage.get("cache_creation_input_tokens", 0)
        write_1h = 0
    return {
        "input":          usage.get("input_tokens", 0),
        "output":         usage.get("output_tokens", 0),
        "cache_write_5m": write_5m,
        "cache_write_1h": write_1h,
        "cache_read":     usage.get("cache_read_input_tokens", 0),
    }



class Message:
    __slots__ = ("key", "agent_id", "model", "ts", "prompt_id", "tokens")

    def __init__(self, key, agent_id, model, ts, prompt_id, tokens):
        self.key, self.agent_id, self.model = key, agent_id, model
        self.ts, self.prompt_id, self.tokens = ts, prompt_id, tokens

    @property
    def cost(self):
        return compute_spend(self.model, self.tokens)["cost_usd"]


def _starts_prompt(line: dict) -> bool:
    content = (line.get("message") or {}).get("content")
    if isinstance(content, list):
        return not any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
    return not line.get("isMeta")


def read_messages(path: Path, agent_id):
    """API messages in file order, once each, tagged with the prompt they belong to.

    The prompt id is the `promptId` of the latest user line. Transcripts that
    predate `promptId` fall back to the uuid of the user message that started
    the prompt (the latest user line that isn't a tool result).
    """
    messages, by_key = [], {}
    prompt_id = None
    try:
        f = path.open(encoding="utf-8")
    except OSError:
        return messages
    with f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            if d.get("type") == "user":
                if d.get("promptId"):
                    prompt_id = d["promptId"]
                elif _starts_prompt(d) and d.get("uuid"):
                    prompt_id = d["uuid"]
                continue
            msg = d.get("message")
            if not isinstance(msg, dict) or not msg.get("usage"):
                continue
            if msg.get("id"):
                key = f"{msg['id']}:{d.get('requestId')}"
            elif d.get("uuid"):
                key = f"uuid:{d['uuid']}"
            else:
                continue
            if key in by_key:
                continue
            tokens = _usage_tokens(msg["usage"])
            if not any(tokens.values()):
                continue
            m = Message(key, agent_id, msg.get("model") or "unknown",
                        d.get("timestamp") or "", prompt_id, tokens)
            by_key[key] = m
            messages.append(m)
    return messages


def session_transcripts(stdin_data: dict):
    """(agent_id, path) for the main transcript and every sub-agent transcript."""
    files = {}
    main = stdin_data.get("transcript_path")
    if main:
        main = Path(main)
        files[None] = main
        sub_dir = main.with_suffix("") / "subagents"
        if sub_dir.is_dir():
            for p in sorted(sub_dir.rglob("agent-*.jsonl")):
                files[p.stem[len("agent-"):]] = p
    agent_id, agent_path = stdin_data.get("agent_id"), stdin_data.get("agent_transcript_path")
    if agent_id and agent_path:
        files[agent_id] = Path(agent_path)
    return files


def _read_meta(transcript: Path) -> dict:
    try:
        return json.loads(transcript.with_name(transcript.stem + ".meta.json").read_text())
    except (OSError, ValueError):
        return {}


# --- state -------------------------------------------------------------------

@contextmanager
def _locked():
    USAGE_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_state() -> dict:
    try:
        raw = json.loads(STATE_JSON.read_text())
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict) and raw.get("version") == STATE_VERSION:
        return raw
    # Old format: {session_id | "session_id:agent_id": cumulative totals}.
    # Kept under "legacy" and migrated session by session as hooks see them.
    legacy = raw if isinstance(raw, dict) else {}
    return {"version": STATE_VERSION, "sessions": {}, "legacy": legacy,
            "last_sweep": _now_iso()}


def _save_state(state: dict) -> None:
    tmp = STATE_JSON.with_name(f"{STATE_JSON.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state))
    os.replace(tmp, STATE_JSON)


def _new_session() -> dict:
    return {"seen": [], "main_spend": 0.0, "agents": {}, "prompt_id": None,
            "prompt_spend": 0.0, "project": None}


def _legacy_total(totals: dict) -> int:
    cache_5m = totals["cache_write_5m"] if "cache_write_5m" in totals else totals.get("cache_write", 0)
    return (totals.get("input", 0) + totals.get("output", 0) + cache_5m
            + totals.get("cache_write_1h", 0) + totals.get("cache_read", 0))


def _migrate_legacy(state: dict, session_id: str, messages_by_file: dict, sess: dict) -> None:
    """Mark the messages the old tracker already counted as seen.

    The old tracker stored per-file cumulative totals. Transcripts are
    append-only, so the counted messages are the longest prefix of each file
    whose tokens fit within those totals. Files without old totals were never
    recorded.
    """
    legacy = state.get("legacy") or {}
    if not any(k == session_id or k.startswith(f"{session_id}:") for k in legacy):
        return
    seen = set(sess["seen"])
    for agent_id, messages in messages_by_file.items():
        totals = legacy.get(f"{session_id}:{agent_id}" if agent_id else session_id)
        if not isinstance(totals, dict):
            continue
        budget, used = _legacy_total(totals), 0
        for m in messages:
            used += sum(m.tokens.values())
            if used > budget:
                break
            seen.add(m.key)
            _apply(sess, m)
    sess["seen"] = sorted(seen)
    for k in [k for k in legacy if k == session_id or k.startswith(f"{session_id}:")]:
        del legacy[k]


def _apply(sess: dict, m: Message) -> None:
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


def _totals(sess: dict) -> dict:
    agents_spend = sum(a["spend"] for a in sess["agents"].values())
    return {
        "session_spend": round(sess["main_spend"] + agents_spend, 6),
        "agents_spend":  round(agents_spend, 6),
        "agent_count":   sum(1 for a in sess["agents"].values() if a["spend"] > 0),
    }


# --- recording ---------------------------------------------------------------

def _group(messages):
    """One group per (agent, model, UTC day), ordered by last message time."""
    groups = {}
    for m in messages:
        groups.setdefault((m.agent_id, m.model, m.ts[:10]), []).append(m)
    return sorted(groups.values(), key=lambda g: max(x.ts for x in g))


def _format_ts(ts: str) -> str:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return _now_iso()


def _scan(stdin_data):
    files = session_transcripts(stdin_data)
    return files, {agent_id: read_messages(p, agent_id) for agent_id, p in files.items()}


def _has_unseen(messages_by_file, agent_id, seen) -> bool:
    return any(m.key not in seen for m in messages_by_file.get(agent_id, []))


def _hook_agent(stdin_data):
    if stdin_data.get("hook_event_name") == "SubagentStop" or stdin_data.get("agent_id"):
        return stdin_data.get("agent_id")
    return None


def record_hook(stdin_data: dict) -> dict:
    """Record every unseen message in the hook's session. Returns a summary."""
    session_id = stdin_data.get("session_id") or "unknown"
    project = _derive_project(stdin_data.get("cwd") or "")
    hook_agent = _hook_agent(stdin_data)

    if stdin_data.get("hook_event_name") in (None, "Stop", "Interrupt"):
        cw_usage = (stdin_data.get("context_window") or {}).get("current_usage") or {}
        _record_compaction(session_id, cw_usage.get("input_tokens", 0)
                           + cw_usage.get("cache_read_input_tokens", 0)
                           + cw_usage.get("cache_creation_input_tokens", 0))

    with _locked():
        state = _load_state()
        sess = state["sessions"].get(session_id)
        files, messages_by_file = _scan(stdin_data)
        if sess is None:
            sess = _new_session()
            _migrate_legacy(state, session_id, messages_by_file, sess)
        seen = set(sess["seen"])

        # The hook's own transcript may not be flushed yet; wait briefly for it.
        for delay in RETRY_DELAYS:
            if _has_unseen(messages_by_file, hook_agent, seen):
                break
            time.sleep(delay)
            files, messages_by_file = _scan(stdin_data)

        new = [m for msgs in messages_by_file.values() for m in msgs if m.key not in seen]
        metas = {a: _read_meta(p) for a, p in files.items() if a is not None}
        prior_main_cache = sess["main_spend"] > 0

        entries = []
        for group in _group(new):
            last = max(group, key=lambda x: x.ts)
            tokens = {k: sum(m.tokens[k] for m in group) for k in TOKEN_FIELDS}
            for m in sorted(group, key=lambda x: x.ts):
                _apply(sess, m)
                seen.add(m.key)
            agent_id = last.agent_id
            agent_type = None
            if agent_id:
                agent_type = metas.get(agent_id, {}).get("agentType") or (
                    stdin_data.get("agent_type") if agent_id == stdin_data.get("agent_id") else None)
                sess["agents"][agent_id]["agent_type"] = agent_type
            entries.append({
                "ts":         _format_ts(last.ts),
                "session_id": session_id,
                "model":      last.model,
                "project":    project,
                "tokens":     tokens,
                "cost_usd":   round(sum(m.cost for m in group), 6),
                "isSubAgent": bool(agent_id),
                "agent_id":   agent_id,
                "agent_type": agent_type,
                "prompt_id":  last.prompt_id,
                **_totals(sess),
            })

        if not seen:
            return {"entries": [], "cache_hit_pct": None, "project": project}

        sess["seen"] = sorted(seen)
        sess["project"] = project
        for agent_id, agent in sess["agents"].items():
            meta = metas.get(agent_id, {})
            agent["description"] = meta.get("description", agent.get("description"))
            agent["agent_type"] = meta.get("agentType") or agent.get("agent_type")
            finished = (bool(meta.get("finished") or meta.get("stoppedByUser"))
                        or agent_id == hook_agent or agent.get("status") == "finished")
            agent["status"] = "finished" if finished else "running"
        state["sessions"][session_id] = sess

        if entries:
            with open(USAGE_JSONL, "a", encoding="utf-8") as f:
                for entry in entries:
                    f.write(json.dumps(entry) + "\n")
        _save_state(state)
        _write_session_file(session_id, sess)

        main_new = [m for m in new if m.agent_id is None]
        if main_new:
            _write_last_turn(session_id, main_new, sess)

    return {
        "entries": entries,
        "cache_hit_pct": _cache_hit_pct(main_new, prior_main_cache),
        "project": project,
    }


def _write_session_file(session_id: str, sess: dict) -> None:
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
    doc = {
        "session_id":   session_id,
        "project":      sess.get("project"),
        "updated":      _now_iso(),
        "prompt_id":    sess["prompt_id"],
        "prompt_spend": round(sess["prompt_spend"], 6),
        "main_spend":   round(sess["main_spend"], 6),
        **_totals(sess),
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
    path = SESSIONS_DIR / f"{session_id}.json"
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(doc))
    os.replace(tmp, path)


def _write_last_turn(session_id: str, main_new, sess: dict) -> None:
    """Legacy status line source; replaced by the session file."""
    tokens = {k: sum(m.tokens[k] for m in main_new) for k in TOKEN_FIELDS}
    LAST_TURN_JSON.write_text(json.dumps({
        "session_id": session_id,
        **tokens,
        "cost_usd":   round(sess["prompt_spend"], 6),
    }))


def _cache_hit_pct(main_new, prior_cache: bool):
    if not main_new or not prior_cache:
        return None
    cache_read = sum(m.tokens["cache_read"] for m in main_new)
    total_in = sum(m.tokens["input"] + m.tokens["cache_read"] + m.tokens["cache_write_5m"]
                   + m.tokens["cache_write_1h"] for m in main_new)
    if total_in < 1000:
        return None
    return int(cache_read * 100 / total_in)

"""Per-message spend ledger for Claude Code.

Every recording hook scans all of a session's transcripts (main thread plus
every sub-agent) and records each API message not seen before, keyed on
`message.id` + `requestId`. The read-record-write cycle runs under an
exclusive lock on the state file, so parallel hooks can't double-count.
See docs/adr/adr-spend-recording.md.
"""
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from ..ledger_common import apply as _apply
from ..ledger_common import apply_in_order as _apply_in_order
from ..ledger_common import commit as _commit
from ..ledger_common import count as _count
from ..ledger_common import text as _text
from ..ledger_common import format_ts as _format_ts
from ..ledger_common import locked
from ..ledger_common import now_iso as _now_iso
from ..ledger_common import totals as _totals
from ..ledger_common import write_json_atomic
from .compute_spend import compute_spend
from .model_pricing import COMPACTION_DIR, STATE_JSON, USAGE_DIR, USAGE_JSONL

STATE_VERSION = 2
SESSIONS_DIR = USAGE_DIR / "sessions"
LOCK_FILE = USAGE_DIR / "state.lock"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
PRUNE_AFTER = 7 * 86400  # seconds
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
    cc = usage.get("cache_creation")
    if isinstance(cc, dict) and cc:
        write_5m = cc.get("ephemeral_5m_input_tokens", 0)
        write_1h = cc.get("ephemeral_1h_input_tokens", 0)
    else:
        # Legacy transcript without per-TTL breakdown — treat as 5m
        write_5m = usage.get("cache_creation_input_tokens", 0)
        write_1h = 0
    return {
        "input":          _count(usage.get("input_tokens")),
        "output":         _count(usage.get("output_tokens")),
        "cache_write_5m": _count(write_5m),
        "cache_write_1h": _count(write_1h),
        "cache_read":     _count(usage.get("cache_read_input_tokens")),
    }



class Message:
    __slots__ = ("key", "agent_id", "model", "ts", "prompt_id", "tokens", "complete", "last")

    def __init__(self, key, agent_id, model, ts, prompt_id, tokens, complete=True):
        self.key, self.agent_id, self.model = key, agent_id, model
        self.ts, self.prompt_id, self.tokens = ts, prompt_id, tokens
        # `complete`: the latest line has a stop_reason. `last`: the file's final message.
        self.complete, self.last = complete, False

    @property
    def cost(self):
        return compute_spend(self.model, self.tokens)["cost_usd"]


def _starts_prompt(line: dict) -> bool:
    message = line.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        return not any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
    return not line.get("isMeta")


def read_messages(path: Path, agent_id):
    """API messages in file order, once each, tagged with the prompt they belong to.

    Claude Code writes one line per content block of a message, and early
    lines can carry partial `output_tokens`, so a message's usage, time and
    model come from its latest line.

    The prompt id is the `promptId` of the latest user line. Transcripts that
    predate `promptId` fall back to the uuid of the user message that started
    the prompt (the latest user line that isn't a tool result).
    """
    messages, by_key = [], {}
    prompt_id, last_key = None, None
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
                if _text(d.get("promptId")):
                    prompt_id = d["promptId"]
                elif _starts_prompt(d) and _text(d.get("uuid")):
                    prompt_id = d["uuid"]
                continue
            msg = d.get("message")
            if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                continue
            if _text(msg.get("id")):
                key = f"{msg['id']}:{d.get('requestId')}"
            elif _text(d.get("uuid")):
                key = f"uuid:{d['uuid']}"
            else:
                continue
            tokens = _usage_tokens(msg["usage"])
            if not any(tokens.values()):
                continue
            model = _text(msg.get("model")) or "unknown"
            ts, complete = _text(d.get("timestamp")), bool(msg.get("stop_reason"))
            last_key = key
            m = by_key.get(key)
            if m is not None:
                m.tokens, m.model, m.complete = tokens, model, complete
                m.ts = ts or m.ts
                continue
            m = Message(key, agent_id, model, ts, prompt_id, tokens, complete)
            by_key[key] = m
            messages.append(m)
    if last_key:
        by_key[last_key].last = True
    return messages


def _file_agent_id(path: Path) -> str:
    return path.stem[len("agent-"):]


def _payload_agent_id(stdin_data: dict):
    """The hook agent's id, keyed like the sub-agent folder scan when possible.

    A payload transcript named `agent-<id>.jsonl` is keyed `<id>`, the same
    key the scan of `<session>/subagents` gives it, so it isn't read twice.
    """
    agent_id, agent_path = stdin_data.get("agent_id"), stdin_data.get("agent_transcript_path")
    if agent_id and agent_path:
        path = Path(agent_path)
        if path.name.startswith("agent-") and path.suffix == ".jsonl":
            return _file_agent_id(path)
    return agent_id


def session_transcripts(stdin_data: dict):
    """(agent_id, path) for the main transcript and every sub-agent transcript."""
    files, resolved = {}, set()

    def add(agent_id, path):
        real = path.resolve()
        if real not in resolved:
            resolved.add(real)
            files[agent_id] = path

    main = stdin_data.get("transcript_path")
    if main:
        main = Path(main)
        add(None, main)
        sub_dir = main.with_suffix("") / "subagents"
        if sub_dir.is_dir():
            for p in sorted(sub_dir.rglob("agent-*.jsonl")):
                add(_file_agent_id(p), p)
    agent_path = stdin_data.get("agent_transcript_path")
    if stdin_data.get("agent_id") and agent_path:
        add(_payload_agent_id(stdin_data), Path(agent_path))
    return files


def _read_meta(transcript: Path) -> dict:
    try:
        return json.loads(transcript.with_name(transcript.stem + ".meta.json").read_text())
    except (OSError, ValueError):
        return {}


# --- state -------------------------------------------------------------------

def _locked():
    return locked(LOCK_FILE)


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
            "last_sweep": time.time()}


def _save_state(state: dict) -> None:
    write_json_atomic(STATE_JSON, state)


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


# --- recording ---------------------------------------------------------------

def _scan(stdin_data):
    files = session_transcripts(stdin_data)
    return files, {agent_id: read_messages(p, agent_id) for agent_id, p in files.items()}


def _drop_before(messages_by_file: dict, until: float) -> dict:
    """Messages after `until`; ones without a usable time count as recorded."""
    return {a: [m for m in msgs if (_parse_ts(m.ts) or 0.0) > until]
            for a, msgs in messages_by_file.items()}


def _drop_unfinished(messages_by_file: dict, running) -> dict:
    """Hold back a running sub-agent's last message while it may still be streaming.

    It is recorded once its stop_reason lands, a later message follows it, or
    the agent finishes. The main thread and finished agents are taken as is.
    """
    return {a: [m for m in msgs if not (a in running and m.last and not m.complete)]
            for a, msgs in messages_by_file.items()}


def _is_finished(meta: dict, agent_id, hook_agent, sess: dict) -> bool:
    return (bool(meta.get("finished") or meta.get("stoppedByUser")) or agent_id == hook_agent
            or (sess["agents"].get(agent_id) or {}).get("status") == "finished")


def _has_unseen(messages_by_file, agent_id, seen) -> bool:
    return any(m.key not in seen for m in messages_by_file.get(agent_id, []))


def _hook_agent(stdin_data):
    if stdin_data.get("hook_event_name") == "SubagentStop" or stdin_data.get("agent_id"):
        return _payload_agent_id(stdin_data)
    return None


def record_hook(stdin_data: dict) -> dict:
    """Record every unseen message in the hook's session. Returns a summary.

    `SessionStart` also sweeps other sessions' transcripts changed since the
    last sweep (leftovers written after their last hook) and prunes stale
    per-session files and state.
    """
    session_id = stdin_data.get("session_id") or "unknown"
    project = _derive_project(stdin_data.get("cwd") or "")
    event = stdin_data.get("hook_event_name")

    if event in (None, "Stop", "Interrupt"):
        cw_usage = (stdin_data.get("context_window") or {}).get("current_usage") or {}
        _record_compaction(session_id, cw_usage.get("input_tokens", 0)
                           + cw_usage.get("cache_read_input_tokens", 0)
                           + cw_usage.get("cache_creation_input_tokens", 0))

    with _locked():
        state = _load_state()
        # Nothing is pending at session start, so don't wait for a flush.
        entries, main_new, prior_main_cache = _record_session(
            state, stdin_data, project, wait=event != "SessionStart")
        if event == "SessionStart":
            entries += _sweep(state, skip=session_id)
        _save_state(state)

    return {
        "entries": entries,
        "cache_hit_pct": _cache_hit_pct(main_new, prior_main_cache),
        "project": project,
    }


def _record_session(state: dict, stdin_data: dict, project: str, wait: bool):
    """Record one session's unseen messages. Caller holds the lock.

    State is saved before the session's entries are logged, so a hook that
    dies part-way (say mid-sweep) can't make the next hook log them again.
    """
    session_id = stdin_data.get("session_id") or "unknown"
    hook_agent = _hook_agent(stdin_data)
    sess = state["sessions"].get(session_id)
    files, messages_by_file = _scan(stdin_data)
    if sess is None:
        sess = _new_session()
        _migrate_legacy(state, session_id, messages_by_file, sess)
    seen = set(sess["seen"])
    until = _parse_ts(sess.get("seen_until"))
    if until is not None:
        # Pruned session: everything up to `seen_until` was already recorded.
        messages_by_file = _drop_before(messages_by_file, until)

    # The hook's own transcript may not be flushed yet; wait briefly for it.
    for delay in RETRY_DELAYS if wait else ():
        if _has_unseen(messages_by_file, hook_agent, seen):
            break
        time.sleep(delay)
        files, messages_by_file = _scan(stdin_data)
        if until is not None:
            messages_by_file = _drop_before(messages_by_file, until)

    metas = {a: _read_meta(p) for a, p in files.items() if a is not None}
    running = {a for a in metas if not _is_finished(metas[a], a, hook_agent, sess)}
    messages_by_file = _drop_unfinished(messages_by_file, running)
    new, keys = [], set()
    for msgs in messages_by_file.values():
        for m in msgs:
            # A message copied into two transcripts is still one API call.
            if m.key not in seen and m.key not in keys:
                keys.add(m.key)
                new.append(m)
    prior_main_cache = sess["main_spend"] > 0

    entries = []
    seen.update(m.key for m in new)
    for group, last, running in _apply_in_order(sess, new):
        tokens = {k: sum(m.tokens[k] for m in group) for k in TOKEN_FIELDS}
        agent_id = last.agent_id
        agent_type = None
        if agent_id:
            agent = sess["agents"][agent_id]
            # Later hooks may not know the type; keep the one already stored.
            agent_type = (metas.get(agent_id, {}).get("agentType")
                          or (stdin_data.get("agent_type") if agent_id == hook_agent else None)
                          or agent.get("agent_type"))
            agent["agent_type"] = agent_type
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
            **running,
        })

    if not seen and until is None:
        return [], [], prior_main_cache

    sess["seen"] = sorted(seen)
    sess["project"] = project
    if stdin_data.get("transcript_path"):
        sess["transcript"] = stdin_data["transcript_path"]
    for agent_id, agent in sess["agents"].items():
        meta = metas.get(agent_id, {})
        agent["description"] = meta.get("description", agent.get("description"))
        agent["agent_type"] = meta.get("agentType") or agent.get("agent_type")
        agent["status"] = ("finished" if _is_finished(meta, agent_id, hook_agent, sess)
                           else "running")
    state["sessions"][session_id] = sess

    _commit(STATE_JSON, state, USAGE_JSONL, entries)
    _write_session_file(session_id, sess)

    main_new = [m for m in new if m.agent_id is None]
    return entries, main_new, prior_main_cache


# --- sweep -------------------------------------------------------------------

def _transcripts_mtime(main: Path) -> float:
    """Latest change to a session's main or sub-agent transcripts (0 if none exist)."""
    paths = [main]
    sub_dir = main.with_suffix("") / "subagents"
    if sub_dir.is_dir():
        paths += list(sub_dir.rglob("agent-*.jsonl"))
    mtimes = []
    for p in paths:
        try:
            mtimes.append(p.stat().st_mtime)
        except OSError:
            pass
    return max(mtimes, default=0.0)


def _transcript_cwd(path: Path) -> str:
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("cwd"):
                    return d["cwd"]
    except OSError:
        pass
    return ""


def _sweep(state: dict, skip: str) -> list:
    """Record unseen messages from other sessions changed since the last sweep."""
    started = time.time()
    since = _sweep_epoch(state.get("last_sweep"), started)
    entries = []
    for main in sorted(PROJECTS_DIR.glob("*/*.jsonl")):
        session_id = main.stem
        if session_id == skip or _transcripts_mtime(main) < since:
            continue
        sess = state["sessions"].get(session_id) or {}
        project = sess.get("project") or _derive_project(_transcript_cwd(main))
        payload = {"session_id": session_id, "transcript_path": str(main)}
        entries += _record_session(state, payload, project, wait=False)[0]
    # Files changed during this sweep are rescanned next time; dedup makes that safe.
    state["last_sweep"] = started
    _prune_session_files(started - PRUNE_AFTER)
    _prune_state(state, started - PRUNE_AFTER)
    return entries


def _find_transcript(session_id: str, sess: dict):
    path = sess.get("transcript")
    if path and Path(path).exists():
        return Path(path)
    return next(iter(sorted(PROJECTS_DIR.glob(f"*/{session_id}.jsonl"))), None)


def _prune_state(state: dict, cutoff: float) -> None:
    """Keep state from growing with every session ever seen.

    A session whose transcripts haven't changed since `cutoff` swaps its
    `seen` keys for `seen_until`, the latest recorded message time. Transcripts
    are append-only, so if the session is resumed every message up to that time
    is already recorded; its running totals are kept so the resumed session
    continues them. A session whose main transcript is gone (Claude Code
    deletes old transcripts) can't be resumed and is dropped entirely.
    """
    for session_id, sess in list(state["sessions"].items()):
        main = _find_transcript(session_id, sess)
        if main is None:
            del state["sessions"][session_id]
            continue
        sess["transcript"] = str(main)
        if not sess["seen"] or _transcripts_mtime(main) >= cutoff:
            continue
        seen = set(sess["seen"])
        _, messages_by_file = _scan({"session_id": session_id, "transcript_path": str(main)})
        times = [_parse_ts(m.ts) for msgs in messages_by_file.values() for m in msgs
                 if m.key in seen]
        until = max([t for t in times if t is not None] + [_parse_ts(sess.get("seen_until"))
                                                          or 0.0])
        sess["seen_until"] = datetime.fromtimestamp(until, timezone.utc).isoformat()
        sess["seen"] = []


def _parse_ts(ts):
    if not ts or not isinstance(ts, str):
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _prune_session_files(cutoff: float) -> None:
    for path in SESSIONS_DIR.glob("*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass


def _sweep_epoch(value, default: float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            pass
    return default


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
    write_json_atomic(SESSIONS_DIR / f"{session_id}.json", doc)


def _cache_hit_pct(main_new, prior_cache: bool):
    if not main_new or not prior_cache:
        return None
    cache_read = sum(m.tokens["cache_read"] for m in main_new)
    total_in = sum(m.tokens["input"] + m.tokens["cache_read"] + m.tokens["cache_write_5m"]
                   + m.tokens["cache_write_1h"] for m in main_new)
    if total_in < 1000:
        return None
    return int(cache_read * 100 / total_in)

"""Per-message spend ledger for Codex.

Every recording hook finds all of a session's rollout files (the main thread,
spawned sub-agents and auto-review threads, linked by the parent session id
in their `session_meta`) and records each `token_usage_record` not seen
before, keyed on its `response_id`. Cumulative `token_count` events are not
used. `SessionStart` also sweeps leftovers from other sessions' rollouts
changed since the last sweep. See docs/adr/adr-spend-recording.md.
"""
import json
import os
import time
from datetime import datetime
from pathlib import Path

from ..ledger_common import (PRUNE_AFTER, after_seen_until, apply, apply_in_order, commit, count,
                             format_ts, locked, now_iso, prompt_cache_hit_pct, prune_session_files,
                             prune_sessions, text, write_json_atomic, write_session_file)
from .compute_spend import compute_spend
from .model_pricing import STATE_JSON, USAGE_DIR, USAGE_JSONL

STATE_VERSION = 2
SESSIONS_ROOT = Path.home() / ".codex/sessions"
LOCK_FILE = USAGE_DIR / "state.lock"
SESSIONS_DIR = USAGE_DIR / "sessions"
TOKEN_FIELDS = ("input", "output", "cache_read", "reasoning")
# Codex can fire Stop before the final record reaches the rollout file.
RETRY_DELAYS = (0.1, 0.15, 0.2, 0.25)
AUTO_REVIEW = "auto-review"
TASK_ENDED = ("task_complete", "turn_aborted")


def _derive_project(cwd: str) -> str:
    """Return project name from Codex cwd, ignoring system and cache paths."""
    if not cwd:
        return "unknown"
    cwd = cwd.rstrip("/")
    home = str(Path.home())
    codex_wt = home + "/.codex/worktrees/"
    if cwd.startswith(codex_wt):
        parts = cwd[len(codex_wt):].split("/", 1)
        return parts[1] if len(parts) == 2 else "unknown"
    junk = [home + "/Library/", home + "/.codex", home + "/Documents/Codex/"]
    if cwd == home or any(cwd.startswith(p) for p in junk):
        return "unknown"
    if "/worktree/" in cwd:
        return os.path.basename(cwd[:cwd.index("/worktree/")])
    base = os.path.basename(cwd)
    if base.startswith("worktree_") or base.startswith("worktree-"):
        parent = os.path.dirname(cwd)
        return os.path.basename(parent) if parent != home else "unknown"
    return base if base else "unknown"


# --- rollout files -----------------------------------------------------------

class Record:
    __slots__ = ("key", "agent_id", "model", "ts", "prompt_id", "tokens", "credits", "cost")

    def __init__(self, key, agent_id, model, ts, prompt_id, tokens):
        self.key, self.agent_id, self.model = key, agent_id, model
        self.ts, self.prompt_id, self.tokens = ts, prompt_id, tokens
        spend = compute_spend(model, tokens)
        self.credits, self.cost = spend["credits"], spend["cost_usd"]

    @property
    def cache_tokens(self):
        """Input split for the cache hit rate. Codex reports no cache writes."""
        return {"input": self.tokens["input"], "cache_read": self.tokens["cache_read"],
                "cache_write": 0}


def read_meta(path: Path) -> dict:
    """The file's own `session_meta` payload (its first line)."""
    try:
        with path.open(encoding="utf-8") as f:
            d = json.loads(f.readline())
    except (OSError, ValueError):
        return {}
    if isinstance(d, dict) and d.get("type") == "session_meta":
        return d.get("payload") or {}
    return {}


def agent_type(meta: dict):
    sub = (meta.get("source") or {}).get("subagent") if isinstance(meta.get("source"), dict) else None
    if not isinstance(sub, dict):
        return None
    if sub.get("other") == "guardian":
        return AUTO_REVIEW
    spawn = sub.get("thread_spawn") or {}
    return (spawn.get("agent_role") or spawn.get("agent_nickname") or meta.get("agent_nickname")
            or spawn.get("agent_path") or meta.get("agent_path"))


def description(meta: dict):
    """A spawned thread's agent path (`/root/<task>`); auto-review threads have none."""
    sub = (meta.get("source") or {}).get("subagent") if isinstance(meta.get("source"), dict) else None
    if not isinstance(sub, dict) or sub.get("other") == "guardian":
        return None
    spawn = sub.get("thread_spawn") or {}
    return text(spawn.get("agent_path")) or text(meta.get("agent_path")) or None


def task_progress(path: Path):
    """(tasks started, last task event) from the rollout's turn lifecycle events."""
    started, last = 0, None
    try:
        f = path.open(encoding="utf-8")
    except OSError:
        return started, last
    with f:
        for line in f:
            if '"event_msg"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            p = d.get("payload") if isinstance(d, dict) else None
            kind = p.get("type") if isinstance(p, dict) else None
            if kind == "task_started":
                started += 1
            if kind == "task_started" or kind in TASK_ENDED:
                last = kind
    return started, last


def _update_agents(sess: dict, metas: dict, progress: dict, stopped_thread) -> None:
    """Refresh each agent's type, description and status.

    An agent is finished once its latest task ended in its rollout, or once
    its `SubagentStop` fired and no task has started since (threads such as
    auto-review are reused). Until then it is running.
    """
    if stopped_thread in metas:
        agent = sess["agents"].setdefault(stopped_thread, {"spend": 0.0})
        agent["stopped_turns"] = progress[stopped_thread][0]
    for agent_id, agent in sess["agents"].items():
        meta = metas.get(agent_id)
        if meta is not None:
            agent["agent_type"] = agent_type(meta) or agent.get("agent_type")
            agent["description"] = description(meta)
        if agent_id not in progress:
            continue
        started, last = progress[agent_id]
        stopped = agent.get("stopped_turns")
        ended = last in TASK_ENDED or (stopped is not None and started <= stopped)
        agent["status"] = "finished" if ended else "running"


def read_records(path: Path, session_id: str):
    """Token usage records in file order, priced, tagged with their thread."""
    file_thread = read_meta(path).get("id")
    records, turn_models, last_model = [], {}, None
    try:
        f = path.open(encoding="utf-8")
    except OSError:
        return records
    with f:
        for line in f:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            p = d.get("payload")
            if not isinstance(p, dict):
                continue
            if d.get("type") == "turn_context":
                if text(p.get("model")):
                    turn_models[text(p.get("turn_id"))] = last_model = p["model"]
                continue
            if d.get("type") != "token_usage_record" or not text(p.get("response_id")):
                continue
            u = p.get("usage")
            if not isinstance(u, dict):
                continue
            cached = count(u.get("cached_input_tokens"))
            tokens = {
                "input":      max(count(u.get("input_tokens")) - cached, 0),
                "output":     count(u.get("output_tokens")),
                "cache_read": cached,
                "reasoning":  count(u.get("reasoning_output_tokens")),
            }
            if not any(tokens.values()):
                continue
            # Early records carry no model; the turn's context names it.
            model = (text(p.get("model")) or turn_models.get(text(p.get("turn_id"))) or last_model
                     or "unknown")
            thread = text(p.get("thread_id")) or file_thread
            records.append(Record(
                p["response_id"], None if thread == session_id else thread, model,
                text(d.get("timestamp")), text(p.get("root_turn_id")) or text(p.get("turn_id")) or None,
                tokens,
            ))
    return records


def _day_key(path: Path):
    try:
        rel = path.parent.relative_to(SESSIONS_ROOT)
    except ValueError:
        return None
    return "/".join(rel.parts) if len(rel.parts) == 3 else None


def _rollouts():
    return SESSIONS_ROOT.glob("*/*/*/rollout-*.jsonl")


def _find_main(session_id: str):
    return next(iter(SESSIONS_ROOT.glob(f"*/*/*/rollout-*{session_id}.jsonl")), None)


def session_files(session_id: str, main):
    """Every rollout file of the session: main thread first, then linked threads."""
    files = [main] if main else []
    since = _day_key(main) if main else None
    for p in sorted(_rollouts()):
        if p == main:
            continue
        day = _day_key(p)
        if since and day and day < since:
            continue  # threads never start before their session
        if read_meta(p).get("session_id") == session_id:
            files.append(p)
    return files


def resolve_session(stdin_data: dict):
    """(session id, main rollout path) for a hook payload."""
    session_id = stdin_data.get("session_id") or "unknown"
    for key in ("transcript_path", "agent_transcript_path"):
        path = stdin_data.get(key)
        if path and Path(path).exists():
            meta = read_meta(Path(path))
            if meta.get("session_id"):
                session_id = meta["session_id"]
            if meta.get("id") == session_id:
                return session_id, Path(path)
            break
    return session_id, _find_main(session_id)


# --- state -------------------------------------------------------------------

def _load_state() -> dict:
    try:
        raw = json.loads(STATE_JSON.read_text())
    except (OSError, ValueError):
        raw = None
    if isinstance(raw, dict) and raw.get("version") == STATE_VERSION:
        return raw
    # Old format: {session_id: cumulative main-thread token_count totals}.
    # Kept under "legacy" and migrated session by session as hooks see them.
    legacy = raw if isinstance(raw, dict) else {}
    return {"version": STATE_VERSION, "sessions": {}, "legacy": legacy, "last_sweep": now_iso()}


def _new_session() -> dict:
    return {"seen": [], "main_spend": 0.0, "agents": {}, "prompt_id": None,
            "prompt_spend": 0.0, "project": None}


def _migrate_legacy(state: dict, session_id: str, main_records, sess: dict) -> None:
    """Mark the main-thread records the old tracker already counted as seen.

    The old tracker stored the main rollout's cumulative totals. Rollouts are
    append-only, so the counted records are the longest prefix whose input +
    output fits within those totals. Sub-agent and auto-review threads were
    never recorded.
    """
    totals_ = (state.get("legacy") or {}).pop(session_id, None)
    if not isinstance(totals_, dict):
        return
    budget, used = totals_.get("input", 0) + totals_.get("output", 0), 0
    seen = set(sess["seen"])
    for r in main_records:
        if r.agent_id is not None:
            continue
        used += r.tokens["input"] + r.tokens["cache_read"] + r.tokens["output"]
        if used > budget:
            break
        seen.add(r.key)
        apply(sess, r)
    sess["seen"] = sorted(seen)


# --- recording ---------------------------------------------------------------

def _scan(session_id, files):
    return {p: read_records(p, session_id) for p in files}


def _record_session(state, session_id, main, project, wait_for=None, hook_agent=(None, None),
                    stopped=None):
    """Record the session's unseen records. Returns the new log entries.

    `stopped` is the thread id whose `SubagentStop` fired, if any.

    State is saved before the session's entries are logged, so a hook that
    dies part-way (say mid-sweep) can't make the next hook log them again.
    """
    files = session_files(session_id, main)
    by_file = _scan(session_id, files)
    sess = state["sessions"].get(session_id)
    if sess is None:
        sess = _new_session()
        if main:
            _migrate_legacy(state, session_id, by_file.get(main, []), sess)
    seen = set(sess["seen"])

    if wait_for is not None:
        for delay in RETRY_DELAYS:
            if any(r.key not in seen for r in by_file.get(wait_for, [])):
                break
            time.sleep(delay)
            files = session_files(session_id, main)
            by_file = _scan(session_id, files)
    # Pruned session: everything up to `seen_until` was already recorded.
    by_file = {p: after_seen_until(sess, records) for p, records in by_file.items()}

    types, metas, progress = {}, {}, {}
    for p in files:
        meta = read_meta(p)
        if meta.get("id") and meta.get("id") != session_id:
            types[meta["id"]] = agent_type(meta)
            metas[meta["id"]] = meta
            progress[meta["id"]] = task_progress(p)

    new, keys = [], set()
    for records in by_file.values():
        for r in records:
            if r.key not in seen and r.key not in keys:
                keys.add(r.key)
                new.append(r)
    entries = []
    seen.update(r.key for r in new)
    for g, last, running in apply_in_order(sess, new):
        agent_id = last.agent_id
        a_type = None
        if agent_id:
            agent = sess["agents"][agent_id]
            # Later hooks may not know the type; keep the one already stored.
            a_type = (types.get(agent_id) or (hook_agent[1] if agent_id == hook_agent[0] else None)
                      or agent.get("agent_type"))
            agent["agent_type"] = a_type
        entries.append({
            "ts":         format_ts(last.ts),
            "session_id": session_id,
            "model":      last.model,
            "project":    project,
            "tokens":     {k: sum(r.tokens[k] for r in g) for k in TOKEN_FIELDS},
            "credits":    round(sum(r.credits for r in g), 6),
            "cost_usd":   round(sum(r.cost for r in g), 6),
            "isSubAgent": bool(agent_id),
            "agent_id":   agent_id,
            "agent_type": a_type,
            "prompt_id":  last.prompt_id,
            **running,
        })

    if seen:
        sess["seen"] = sorted(seen)
        sess["project"] = project
        _update_agents(sess, metas, progress, stopped)
        state["sessions"][session_id] = sess
    if entries:
        commit(STATE_JSON, state, USAGE_JSONL, entries)
    if seen:
        write_session_file(SESSIONS_DIR, session_id, sess)
    return entries


def _sweep(state, skip_session):
    """Record leftovers in rollouts changed since the last sweep."""
    started = now_iso()
    try:
        since = datetime.fromisoformat(
            (text(state.get("last_sweep")) or started).replace("Z", "+00:00")).timestamp()
    except ValueError:
        since = 0
    mains = {}
    for p in _rollouts():
        try:
            if p.stat().st_mtime < since:
                continue
        except OSError:
            continue
        meta = read_meta(p)
        sid = meta.get("session_id")
        if sid and sid != skip_session:
            if meta.get("id") == sid or sid not in mains:
                mains[sid] = (p if meta.get("id") == sid else None, meta.get("cwd"))
    entries = []
    for sid, (main, cwd) in sorted(mains.items()):
        main = main or _find_main(sid)
        if main and not cwd:
            cwd = read_meta(main).get("cwd")
        entries += _record_session(state, sid, main, _derive_project(cwd or ""))
    state["last_sweep"] = started
    cutoff = time.time() - PRUNE_AFTER
    prune_session_files(SESSIONS_DIR, cutoff)
    _prune_state(state, cutoff)
    return entries


def _prune_state(state, cutoff: float) -> None:
    """Prune idle and deleted sessions; see ledger_common.prune_sessions.

    A session whose main rollout is gone is dropped.
    """
    by_session, mains = {}, set()
    for p in _rollouts():
        meta = read_meta(p)
        sid = meta.get("session_id") or meta.get("id")
        if sid:
            by_session.setdefault(sid, []).append(p)
            if meta.get("id") == sid:
                mains.add(sid)

    def locate(session_id, sess):
        files = by_session.get(session_id, [])
        if session_id not in mains and _find_main(session_id) is None:
            return None
        mtimes = []
        for p in files:
            try:
                mtimes.append(p.stat().st_mtime)
            except OSError:
                pass

        def scan():
            return [r for p in files for r in read_records(p, session_id)]
        return max(mtimes, default=0.0), scan

    prune_sessions(state, cutoff, locate)


def record_hook(stdin_data: dict) -> dict:
    """Record every unseen record in the hook's session. Returns a summary."""
    event = stdin_data.get("hook_event_name")
    session_id, main = resolve_session(stdin_data)
    project = _derive_project(stdin_data.get("cwd") or os.environ.get("PWD") or "")

    wait_for, stopped = None, None
    if event == "SubagentStop":
        stopped = stdin_data.get("agent_id")
        if stdin_data.get("agent_transcript_path"):
            wait_for = Path(stdin_data["agent_transcript_path"])
            stopped = read_meta(wait_for).get("id") or stopped
    elif event != "SessionStart":
        wait_for = main

    with locked(LOCK_FILE):
        state = _load_state()
        entries = _record_session(
            state, session_id, main, project, wait_for,
            (stdin_data.get("agent_id"), stdin_data.get("agent_type")), stopped)
        if event == "SessionStart":
            entries += _sweep(state, session_id)
        write_json_atomic(STATE_JSON, state)
        sess = state["sessions"].get(session_id) or {}

    # Only the main thread's Stop ends a prompt; other hooks fire mid-prompt
    # or, at SessionStart, on leftovers from a prompt that ended long ago.
    main_stop = event == "Stop" and not stdin_data.get("agent_id")
    return {
        "entries": entries,
        "cache_hit_pct": prompt_cache_hit_pct(sess) if main_stop else None,
        "project": project,
    }

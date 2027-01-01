# ai-plugins

Plugins for Claude Code and Codex CLI, plus a native macOS token usage widget.


## Token usage logs

### Claude

Written by `plugin/hooks/scripts/track-tokens.py` (ledger in `plugin/hooks/hosts/claude/ledger.py`) on every `Stop`, `SubagentStop`, `Interrupt` and `SessionStart` event.

**Location:** `~/.claude/token-usage/usage.jsonl`
**State file:** `~/.claude/token-usage/state.json` (per session: the messages already recorded and the running totals, plus the last sweep time; locked via `state.lock`)
**Session file:** `~/.claude/token-usage/sessions/<session_id>.json` (the session's latest totals, overwritten on every hook that records)

```json
{
  "ts": "2026-05-07T10:00:00Z",
  "session_id": "uuid",
  "model": "claude-sonnet-4-6",
  "project": "ai-plugins",
  "tokens": { "input": 45, "output": 1823, "cache_write_5m": 0, "cache_write_1h": 8420, "cache_read": 112074 },
  "cost_usd": 0.048312,
  "isSubAgent": false,
  "agent_id": null,
  "agent_type": null,
  "prompt_id": "uuid",
  "session_spend": 3.512,
  "agents_spend": 1.1,
  "agent_count": 2
}
```

- Spend is recorded **once per API message** (`message.id` + `requestId`). Every recording hook scans the session's main transcript and all sub-agent transcripts (`<session>/subagents/agent-*.jsonl`) and records only messages it hasn't seen before, so repeated or parallel hooks can't double-count. See `docs/adr/adr-spend-recording.md`.
- Each session's state is saved **before** its entries are appended to the log (both hosts), so a hook that dies part-way can lose those entries but never log them twice. Malformed transcript lines are skipped.
- A message's usage comes from its **latest** transcript line: Claude Code writes one line per content block, and early lines can carry partial `output_tokens`. The last message of a still-running sub-agent is held back while its latest line has no `stop_reason`; it is recorded once that lands, another message follows, or the agent finishes.
- **`SessionStart` sweep:** besides its own session, `SessionStart` scans every other session's transcripts (`~/.claude/projects/*/<session>.jsonl` and its sub-agents) changed since the last sweep and records their unseen messages, so usage written after a session's last hook is counted. Unchanged transcripts are skipped. The first sweep after install starts from that moment and doesn't backfill history.
- **Pruning (same sweep):** session files older than 7 days are deleted. A session whose transcripts haven't changed in 7 days has its list of seen message keys replaced by `seen_until` (its latest recorded message time); its running totals stay. Transcripts are append-only, so if the session is resumed, messages up to `seen_until` are treated as already recorded and the new ones continue the old totals. If none of its recorded messages has a usable time, its seen keys are kept instead. A session whose transcript no longer exists (Claude Code deletes old transcripts) is dropped from state.
- One entry per (session, agent, model, UTC day) group of new messages. `ts` is the group's last message time, so a hook spanning midnight UTC writes one entry per day. A hook with nothing new writes nothing.
- `project` is the **basename** of `cwd`, with worktree paths (`/.claude/worktrees/<name>`) resolved to the parent project name.
- `prompt_id` is the transcript's `promptId` of the user message that started the prompt (or that message's `uuid` in transcripts without `promptId`).
- `session_spend`, `agents_spend` and `agent_count` are the session's running totals after this entry, so readers only need the latest entry.
- About 6% of Claude Code's own cost total comes from requests that never reach a transcript; they are not recorded.
- Cost rates per model (USD/million): see `plugin/hooks/hosts/claude/model_pricing.py`. Enterprise usage is billed at these standard API rates.
- Set `TOKEN_USAGE_NO_NOTIFY=1` to turn off the low-cache-hit notification.

Session file:

```json
{
  "session_id": "uuid",
  "project": "ai-plugins",
  "updated": "2026-05-07T10:00:00Z",
  "prompt_id": "uuid",
  "prompt_spend": 1.52,
  "prompt_tokens": { "input": 37, "cache_read": 293471, "cache_write": 31058 },
  "prompt_cache_hit_pct": 90,
  "main_spend": 11.27,
  "session_spend": 12.37,
  "agents_spend": 1.1,
  "agent_count": 2,
  "agents": [
    { "agent_id": "a1b2", "agent_type": "Explore", "description": "find files",
      "model": "claude-sonnet-4-6", "status": "finished", "spend": 0.6 }
  ]
}
```

`prompt_spend` is the main thread's spend for the last prompt and never includes sub-agent spend. `prompt_tokens` is that prompt's main-thread input split for the cache hit rate (`cache_write` is both TTLs; always 0 for Codex), and `prompt_cache_hit_pct` is `cache_read` over all three, as an integer percent, or `null` for the session's first prompt and for prompts under 1000 input tokens. The low-cache-hit notification and the status line both use it. Agent `status` is `running` or `finished` (from the sub-agent's `.meta.json`, or its `SubagentStop`).

### Codex

Written by `plugin/hooks/scripts/track-tokens.py` (ledger in `plugin/hooks/hosts/codex/ledger.py`) on every `Stop`, `SubagentStop`, `Interrupt` and `SessionStart` event.

**Location:** `~/.codex/token-usage/usage.jsonl`
**State file:** `~/.codex/token-usage/state.json` (per session: the responses already recorded and the running totals; locked via `state.lock`)
**Session file:** `~/.codex/token-usage/sessions/<session_id>.json` (same shape as the Claude session file, overwritten on every hook that records)

```json
{
  "ts": "2026-05-07T10:00:00Z",
  "session_id": "uuid",
  "model": "gpt-5.5",
  "project": "ai-plugins",
  "tokens": { "input": 45, "output": 1823, "cache_read": 112074, "reasoning": 342 },
  "credits": 1.5525,
  "cost_usd": 0.0621,
  "isSubAgent": true,
  "agent_id": "thread-uuid",
  "agent_type": "auto-review",
  "prompt_id": "turn-uuid",
  "session_spend": 3.512,
  "agents_spend": 1.1,
  "agent_count": 2
}
```

- Spend is recorded **once per response**: each `token_usage_record` in the rollout files (`~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`), keyed on `response_id`. Cumulative `token_count` events are not used.
- Every recording hook scans the session's main rollout plus every rollout whose `session_meta.session_id` is the session id: spawned sub-agents (`source.subagent.thread_spawn`) and auto-review threads (`source.subagent.other: "guardian"`). Entries are attributed by the record's `thread_id`; the main thread has `agent_id: null`.
- `agent_type` is `auto-review` for auto-review threads, otherwise the sub-agent's role, nickname or path.
- `SessionStart` also records leftovers from other sessions' rollouts changed since the last sweep (`last_sweep` in the state file).
- **Pruning (same sweep):** session files older than 7 days are deleted. A session whose rollouts haven't changed in 7 days has its seen response ids replaced by `seen_until`, as for Claude; a session whose main rollout no longer exists is dropped from state.
- **Session file:** agent rows use the entry's `agent_type`; `description` is a spawned thread's `agent_path` (`/root/<task>`) and `null` for auto-review. Agent `status` is `finished` once the thread's latest turn event in its rollout is `task_complete` or `turn_aborted`, or once its `SubagentStop` fired and no `task_started` has followed. Otherwise it is `running`; auto-review threads are reused, so a new task makes them `running` again.
- Grouping, dating, `prompt_id` and running totals follow the Claude rules above. `prompt_id` is the record's `root_turn_id`, so a sub-agent's spend carries the parent prompt's id.
- A record without a model is priced with its turn's `turn_context` model.
- `tokens.input` is fresh non-cached input only; cached input is stored separately as `tokens.cache_read`.
- `tokens.reasoning` is informational: Codex `output_tokens` already includes reasoning, so reasoning is charged once, as part of output.
- Old-format state (per-session cumulative totals) is migrated on the session's next hook: the main-thread records those totals cover are marked seen. Sub-agent and auto-review records were never logged, so they are recorded then.
- No Codex status line. `$spend` shows the session file as a breakdown (see below).
- Cost rates per model (credits/million, converted to USD): see `plugin/hooks/hosts/codex/model_pricing.py`.

### Spend command

`plugin/hooks/scripts/spend-command.py <claude|codex>` runs on `UserPromptSubmit` in both hosts. A prompt that is exactly the command (`/spend` or `/claude-assistant:spend` in Claude Code, `$spend` or `$codex-assistant:spend` in Codex) is blocked, and the host's session file is shown as a breakdown. The command with more text is blocked with a warning; every other prompt passes through. A blocked prompt makes no model call, and the block `reason` is shown to the user but not added to the model's context (checked in Claude Code 2.1.352 and the Codex 0.180.0 TUI). The `spend` skill (`plugin/skills/spend/`, shared by both hosts) is a placeholder so each host lists the command; the model can't invoke it on its own. Codex's implicit-invocation policy lives alongside it in `plugin/skills/spend/agents/openai.yaml`, which Claude never reads.

## Token usage widget

Native macOS floating panel built with SwiftUI + Swift Charts. Reads from both Claude and Codex logs.

**Build & run:**
```bash
cd token-usage-app
./build.sh       # compile
./build.sh run   # compile + open
```

> SPM (`swift build`) is broken on macOS 26 beta — `build.sh` uses `swiftc` directly.

**Key behaviours:**
- Floats at bottom-right corner, always on top, shows on all spaces.
- Source picker: All / Claude / Codex — filters chart and project list.
- Day = 7 daily bars, Week = 5 weekly bars, Month = 5 monthly bars.
- Drag chart left/right to slide the time window.
- Tap a bar to show its cost in the footer; tap again to deselect.
- File-watches both `usage.jsonl` files — updates live without restart.
- Registers as a login item via `SMAppService` on first launch.

## Plugin installation

**Claude Code:**
```bash
claude plugin marketplace add lamphamTL/ai-plugins --sparse .claude-plugin plugin
claude plugin install claude-assistant@ai-plugins
```

**Codex:**
```bash
codex plugin marketplace add lamphamTL/ai-plugins
codex plugin add codex-assistant@ai-plugins
```

## Updating plugins after hook changes

The marketplace sparse clone does not auto-pull on reinstall.

**Claude Code:**
```bash
git -C ~/.claude/plugins/marketplaces/ai-plugins pull
claude plugins uninstall claude-assistant@ai-plugins
claude plugins install claude-assistant@ai-plugins
```

**Codex:**
```bash
codex plugin marketplace upgrade ai-plugins
```

## HTML snapshot

`token-usage-app/snapshot.html` is a hand-maintained interactive HTML mirror of the
SwiftUI panel. Whenever you change UI under `token-usage-app/Sources/TokenUsageApp/Views/`
(layout, colours, controls, chart modes, interactions, footer formatting), update
`snapshot.html` in the same change to keep them in sync.

Elements to keep aligned:
- Panel layout: header row, source picker, weekly credits bar (Codex only), nav bar,
  chart, footer.
- Source picker options (currently All / Claude / Codex).
- Time range tabs (Day / Week / Month) and bar count behaviour.
- Chart modes (Spend / Cost per event / Event count / Cache hit) and footer formatting
  per mode.
- Filter menu structure (Project, Model, Reset, Reload, Open in window).
- Colour palette + glass background + corner radius.

Data is synthetic and ranges may stay as-is unless the real-app ranges shift dramatically.

## Pull requests

- Always open PRs against `develop`: `gh pr create --base develop`. `main` is the default branch, so omitting `--base` targets it by mistake.
- `main` only receives release PRs from `develop`. Every push to `main` runs `release.yml` and republishes the GitHub Release.

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues on `lamphamTL/ai-plugins` (via `gh`). See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` + `docs/adr/` at the repo root. See `docs/agents/domain.md`.

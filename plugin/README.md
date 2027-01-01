# ai-plugins shared plugin

One plugin source shared by two installers: Claude Code reads `.claude-plugin/plugin.json` (wires `hooks/claude.json`); Codex reads `.codex-plugin/plugin.json` (wires `hooks/codex.json`). All hook scripts live in this directory — no symlinks, no cross-dir references.

## Layout

```text
plugin/
├── .claude-plugin/plugin.json    # claude-assistant
├── .codex-plugin/plugin.json     # codex-assistant
├── skills/                       # Skills shared by both hosts (statusLine-wizard, spend placeholder)
└── hooks/
    ├── claude.json               # Claude events, ${CLAUDE_PLUGIN_ROOT}
    ├── codex.json                # Codex events, ${PLUGIN_ROOT}
    ├── hosts/{claude,codex}/     # host-specific packages used by the drivers
    └── scripts/
        ├── track-tokens.py       # spend recording hook (both hosts)
        ├── static-dispatch.py    # UserPromptSubmit (both hosts)
        ├── spend-command.py      # UserPromptSubmit: /spend and $spend (both hosts)
        ├── pre-compact.py        # PreCompact (Claude only)
        ├── post-compact.py       # PostCompact (Claude only)
        └── statusline.py         # Claude statusline command
```

Each `hooks.json` sets `INTENT_HOST=claude` or `INTENT_HOST=codex` on the script command so the shared driver imports the right `hosts/<host>/` package.

## Features

### 1. Token Usage Log

**Availability**: Claude + Codex

**Script:** `hooks/scripts/track-tokens.py`
**Hook:** `Stop` (+ `SubagentStop`, `Interrupt` and `SessionStart` for Claude; `SessionStart` also sweeps leftovers from other sessions)

Claude → records each API message once in `~/.claude/token-usage/usage.jsonl`, with the session's running totals, and mirrors the latest totals in `~/.claude/token-usage/sessions/<session_id>.json`.
Codex → appends to `~/.codex/token-usage/usage.jsonl`. `tokens.input` is fresh non-cached input only; cached input is stored separately as `tokens.cache_read`.

Rates per model: see `hooks/hosts/claude/model_pricing.py` (USD/million) and `hooks/hosts/codex/model_pricing.py` (credits/million).

### 2. Live Statusline

**Availability**: Claude only

**Script:** `hooks/scripts/statusline.py`
**Config:** `statusLine` in `~/.claude/settings.json`

```text
[Sonnet 4.6] sid:<uuid> in:37(330529) out:4278 cache(r/w):293471/31058 hit:90% ctx:33%(330.5K) prompt $1.52 session $12.37 (including 2 agents $1.10)
```

Spend comes from the session file (`~/.claude/token-usage/sessions/<session_id>.json`). `prompt` is the main thread's spend for the last prompt, `session` is the session's running spend, and the agent part appears only once sub-agent spend has been recorded. A session with no session file yet shows no spend segment.

`cache(r/w)` and `hit` are the last prompt's main-thread cache reads and writes and its prompt cache hit, the same rate the [Cache Hit Alert](#6-cache-hit-alert) uses. They update when the prompt's hooks record, not on every request. `hit` is green at 90% or more, yellow from 50% and red below; `–` means the prompt was skipped (see the alert's gates) or the session file doesn't have the numbers yet. `in`, `out` and `ctx` are still the latest request's.

Wire via the bundled skill (idempotent):

```
/statusLine-wizard install
```

Re-run after every plugin version bump — `settings.json` hardcodes the cached version path. `/statusLine-wizard status` reports state; `/statusLine-wizard uninstall` removes it. Source: `skills/statusLine-wizard/`.

### 3. Spend Breakdown

**Availability**: Claude + Codex

**Script:** `hooks/scripts/spend-command.py <claude|codex>`
**Hook:** `UserPromptSubmit` (next to the prompt dispatch)
**Placeholder skill:** `skills/spend/`, shared by both hosts. Codex's implicit-invocation policy lives alongside it in `skills/spend/agents/openai.yaml`, which Claude never reads.

Type the command on its own:

| Host | Command |
| :- | :- |
| Claude Code | `/spend` or `/claude-assistant:spend` |
| Codex | `$spend` or `$codex-assistant:spend` (the `$` picker inserts the second form) |

The hook blocks the prompt and shows the breakdown from the host's session file (`~/.claude/token-usage/sessions/<session_id>.json` or `~/.codex/token-usage/sessions/<session_id>.json`, with the session id from the hook payload). A blocked prompt never reaches the model: the command costs nothing, adds nothing to the context window and doesn't change the prompt spend it reports.

```text
Session 3f2a… (ai-plugins)
Last prompt  $1.52
Main thread  $11.27
Agents (2)   $1.10
  Explore          find files       claude-sonnet-4-6  finished  $0.60
  general-purpose  write the tests  claude-opus-4-5    running   $0.50 so far
Session      $12.37
```

- Last prompt spend never includes sub-agents. A running agent shows only the spend recorded so far (`so far`). No per-prompt history.
- The command with more text (`/spend last hour`) is blocked and shows only `/spend takes no instructions. Type /spend on its own.` (`$spend` in Codex). Codex expands a `$spend` mention anywhere in a prompt, so any Codex prompt naming it gets the warning.
- A session with no session file yet shows `No spend recorded yet for this session.`
- Every other prompt passes through untouched.
- The skills exist only so each host lists the command. The model can't invoke them on its own (`disable-model-invocation: true` in Claude Code, `policy.allow_implicit_invocation: false` in `agents/openai.yaml` for Codex). If the hook isn't active, the skill tells the model to reply only `spend hook not active, reinstall the plugin`.
- Codex uses `$spend` because its TUI rejects unknown `/` commands (`Unrecognized command '/spend'`) before hooks run.

### 4. Compaction Analysis

**Availability**: Claude only

**Scripts:** `hooks/scripts/pre-compact.py`, `hooks/scripts/post-compact.py`
**Hooks:** `PreCompact`, `PostCompact`

Snapshots context before compaction, computes delta on next `Stop` via `~/.claude/compaction/*.json`.

### 5. Prompt Dispatch

**Availability**: Claude + Codex

**Script:** `hooks/scripts/static-dispatch.py`
**Hook:** `UserPromptSubmit`

Intercepts prompts matching regex rules and runs corresponding shell commands, suppressing inference.

Config search order (project first):
1. `{cwd}/static-dispatch.json`
2. `~/.claude/static-dispatch.json` (Claude) or `~/.codex/static-dispatch.json` (Codex)

```json
{
  "rule": [
    {"pattern": "^commit[,.]?\\s+(and\\s+)?push[.!]?$", "command": "git add -A && git diff --staged --stat | tail -1 | xargs -I{} git commit -m '{}' && git push"},
    {"pattern": "^commit[.!]?$", "command": "git add -A && git diff --staged --stat | tail -1 | xargs -I{} git commit -m '{}'"},
    {"pattern": "^push[.!]?$", "command": "git push"}
  ]
}
```

Rules match top-to-bottom; first wins. Matched prompt available as `INTENT_PROMPT` env var.

### 6. Cache Hit Alert

**Availability**: Claude + Codex

**Script:** `hooks/scripts/track-tokens.py`
**Hook:** `Stop`

Fires macOS notification when prompt-cache reuse drops below 90% — leading indicator of context/edit changes about to spike cost-per-event.

Prompt cache hit: the main thread's requests for one prompt, added up across every hook that recorded them (a sub-agent finishing mid-prompt doesn't split it). Sub-agent requests are left out.

```
Claude: cache_read / (input + cache_read + cache_write_5m + cache_write_1h)
Codex:  cached_input / (fresh_input + cached_input)
```

The tracker stores it in the session file as `prompt_cache_hit_pct`, next to the prompt's `prompt_tokens`.

Alert via `osascript display notification` with the Submarine sound.

**Gates** (suppress noise):
- the main thread's `Stop` only — never `SubagentStop`, `Interrupt` or `SessionStart` (which only records leftovers from earlier prompts)
- the session had main-thread spend before the prompt — skip the first prompt
- prompt input ≥ 1000 tokens — skip trivial prompts
- hit < 90%

The Claude status line shows the same rate as `hit:<pct>%`.

> **macOS permission:** banners appear only if **System Settings → Notifications → Script Editor → Alert style** is set to `Banners` or `Alerts`. Otherwise sound plays but message routes silently into Notification Center.

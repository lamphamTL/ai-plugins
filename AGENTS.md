# ai-plugins

Plugins for Claude Code and Codex CLI, plus a native macOS token usage widget.


## Token usage logs

### Claude

Written by `plugin/hooks/scripts/track-tokens.py` (host package `plugin/hooks/hosts/claude/`) on every `Stop` event.

**Location:** `~/.claude/token-usage/usage.jsonl`
**State file:** `~/.claude/token-usage/state.json` (per-session cumulative totals for delta computation)

```json
{
  "ts": "2026-05-07T10:00:00Z",
  "session_id": "uuid",
  "model": "claude-sonnet-4-6",
  "project": "ai-plugins",
  "tokens": { "input": 45, "output": 1823, "cache_write": 8420, "cache_read": 112074 },
  "cost_usd": 0.048312,
  "isSubAgent": false
}
```

- `project` is the **basename** of `cwd`, with worktree paths (`/.claude/worktrees/<name>`) resolved to the parent project name.
- Values are **incremental deltas** per Stop event, not cumulative session totals.
- Usage is counted once per API message, deduplicated on `message.id` + `requestId`. Claude Code repeats the same usage on every content-block line of a transcript. Rebuild older inflated logs with `plugin/hooks/scripts/rebuild-claude-usage.py [--dry-run]`.
- Cost rates per model (USD/million): see `plugin/hooks/hosts/claude/model_pricing.py`. Enterprise usage is billed at these standard API rates.

### Codex

Written by `plugin/hooks/scripts/track-tokens.py` (host package `plugin/hooks/hosts/codex/`) on every `Stop` event.

**Location:** `~/.codex/token-usage/usage.jsonl`
**State file:** `~/.codex/token-usage/state.json` (per-session cumulative totals for delta computation)

```json
{
  "ts": "2026-05-07T10:00:00Z",
  "session_id": "uuid",
  "model": "gpt-5.5",
  "project": "ai-plugins",
  "tokens": { "input": 45, "output": 1823, "cache_read": 112074, "reasoning": 342 },
  "cost_usd": 0.062100,
  "isSubAgent": false
}
```

- Token data comes from `token_count` events in the session transcript JSONL (`~/.codex/sessions/`).
- `tokens.input` is fresh non-cached input only; cached input is stored separately as `tokens.cache_read`.
- Reasoning tokens billed at output rate.
- Cost rates per model (USD/million): see `plugin/hooks/hosts/codex/model_pricing.py`.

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

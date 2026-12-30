# ADR-2026-12-30 – Record spend per API message with running totals
**Date:** 2026-12-30  
**Owner:** Lam Pham

---

## Context

The spend tracker recorded a per-file cumulative delta each time a `Stop` or `SubagentStop` hook fired. In December 2026 the token usage widget was always lower than the Claude dashboard, for example $17.12 against $24.63 on 12-16 and $30.09 against $45.81 on 12-22. Investigation found these causes:

- Usage written after the last hook fired was never recorded. Long background sub-agents were logged at about 85% of their real spend, and sub-agents the user stopped at about 78%.
- Pressing Esc fires `Interrupt`, not `Stop`, so interrupted prompts were missed.
- Hooks for the same event run in parallel, and unlocked writes to the shared state file raced. Two sessions on 12-22 were over-logged by $2.07 in total.
- Codex logging had no sub-agent or auto-review spend at all: $10.64 logged against $20.27 in transcripts.

Constraints:

- Hooks are the only trigger. `SessionEnd` hooks share a 1.5 s budget, so they can't be relied on.
- Claude Code repeats the same usage on every transcript line of one API message.
- Claude Code makes some requests that never appear in transcripts, about 6% of its own cost total.

---

## Decision

Spend is recorded per API message, not per hook delta.

- Every recording hook (`Stop`, `SubagentStop`, `Interrupt` and `SessionStart` in Claude Code; `Stop` and `SubagentStop` in Codex) scans all of the session's transcript files, the main thread and every sub-agent. It records only the API messages it hasn't seen before. A message is identified by its message id plus request id, so a message is counted once however many hooks see it.
- The `SessionStart` sweep also records leftovers from other sessions' transcripts that changed since the last check. This recovers spend written after a session's last hook.
- Every log entry carries the session's running totals: session spend, sub-agent spend, agent count and the current prompt. A reader only needs a session's latest entry. A small per-session summary file mirrors that latest state for the status line, and files older than 7 days are pruned.
- The shared state is written under a lock.
- Only spend found in transcripts is recorded. Requests that never reach a transcript are not estimated or topped up.
- The existing log fields keep their meaning. New fields are added, so the token usage widget doesn't change.

Terms follow `GLOSSARY.md` (Prompt, Main thread, Sub-agent spend, Prompt spend, Session spend, Auto-review).

---

## Alternatives Considered

| Option | Pros | Cons | Decision |
|--------|------|------|----------|
| Per-hook cumulative deltas (previous design) | Simple; reads only the files the hook names | Loses usage after the last hook; misses `Interrupt`; races in parallel hooks | ❌ Rejected |
| Poll transcripts from the status line or on a timer | Shows running sub-agents' spend as it accrues | Recording work on every refresh; status line only exists in Claude Code | ❌ Rejected |
| Top up with Claude Code's own cost total | Matches Claude Code's figure, including hidden requests | Only written at session exit; no per-message or per-day breakdown; not available for Codex | ❌ Rejected |
| Per-message recording with running totals | Each message counted once; leftovers recovered on the next session start; readers need one record | Each hook scans all of a session's transcripts; a running sub-agent's spend appears only when a hook fires | ✅ Accepted |

---

## Consequences

**Positive**
- Spend that the old design lost after the last hook is recovered by a later hook or the next session start.
- Duplicate hooks and parallel hooks can't double-count.
- The status line and the spend command read one session's latest state instead of adding up the log.
- Codex sub-agent and auto-review spend is recorded.

**Negative / Trade-offs**
- The recorded total stays about 6% under Claude Code's own cost figure because of requests outside transcripts. This is documented, not corrected.
- While a sub-agent runs, its spend isn't shown until a hook fires.
- Each hook does more file reading as a session's transcripts grow.
- Spend from other surfaces (claude.ai, cloud sessions, other machines) is still out of scope.

---

## Implementation Notes

The historic Claude log was rebuilt once from transcripts using the same per-message rule. The Codex log is not rebuilt for now, so entries before this change keep the old undercount.

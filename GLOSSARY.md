# Token usage

Tracking what Claude Code and Codex sessions cost, and showing it in the status line and the token usage widget.

## Language

**Prompt**:
One message the user sends in a session, and everything Claude does in response to it.
_Avoid_: Turn, event, request

**Main thread**:
The conversation the user types into, as opposed to the sub-agents it starts.
_Avoid_: Main session, parent

**Sub-agent spend**:
The cost of one sub-agent's API calls, foreground or background.
_Avoid_: Agent cost

**Prompt spend**:
The main thread's cost for one prompt. It never includes sub-agent spend, even for sub-agents that prompt started.
_Avoid_: Turn cost, last-turn cost

**Prompt cache hit**:
The share of the main thread's input tokens for one prompt that were read from prompt cache rather than sent fresh or written to it.
_Avoid_: Turn hit, hit rate, last-call hit

**Session spend**:
The running cost of a whole session: every prompt spend and every sub-agent spend found in its transcripts. Requests that never appear in a transcript (about 6% more in Claude Code) are not counted.
_Avoid_: Session total, total cost

**Auto-review**:
In Codex, a separate reviewer model call that decides whether an action needing approval can go ahead without asking the user. It runs as its own thread and is recorded as sub-agent spend of type `auto-review`.
_Avoid_: Guardian (Codex's internal name)

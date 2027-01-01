#!/usr/bin/env python3
import json
import sys
from pathlib import Path

data = json.loads(sys.stdin.read())

model_raw = data.get("model") or {}
model     = model_raw if isinstance(model_raw, str) else (model_raw.get("display_name") or "?")

cw      = (data.get("context_window") or {}).get("current_usage") or {}
in_tok  = cw.get("input_tokens", 0)
out_tok = cw.get("output_tokens", 0)
ctx_pct_raw = float((data.get("context_window") or {}).get("used_percentage") or 0)
ctx_pct = int(round(ctx_pct_raw))

total_in = (in_tok + cw.get("cache_read_input_tokens", 0)
            + cw.get("cache_creation_input_tokens", 0))

session_id = data.get("session_id") or ""

# Spend from the session file written by track-tokens.py. A session with
# no file yet has no recorded spend, so the spend segment is left out.
spend = None
if session_id:
    session_file = Path.home() / ".claude/token-usage/sessions" / f"{session_id}.json"
    try:
        spend = json.loads(session_file.read_text())
    except Exception:
        spend = None


def prompt_cache(spend):
    """(cache_read, cache_write, hit %) for the last prompt's main thread.

    The hit % is the one the low-cache notification uses; None means the
    tracker skipped the prompt (first of the session, or too small). Session
    files written before the tracker stored it fall back to the token counts.
    """
    tokens = (spend or {}).get("prompt_tokens")
    if not isinstance(tokens, dict):
        return None, None, None
    read, write = tokens.get("cache_read", 0), tokens.get("cache_write", 0)
    if "prompt_cache_hit_pct" in spend:
        return read, write, spend["prompt_cache_hit_pct"]
    total = tokens.get("input", 0) + read + write
    return read, write, (int(read * 100 / total) if total else None)


cache_r, cache_w, hit_pct = prompt_cache(spend)

RESET   = "\033[0m"
BOLD    = "\033[1m"
WHITE   = "\033[37m"
CYAN    = "\033[36m"
GREEN   = "\033[32m"
YELLOW  = "\033[33m"
MAGENTA = "\033[35m"
RED     = "\033[31m"
BLUE    = "\033[34m"

ctx_color  = RED if ctx_pct >= 80 else (YELLOW if ctx_pct >= 50 else GREEN)
if hit_pct is None:
    hit_text = f"{WHITE}–{RESET}"
else:
    hit_color = GREEN if hit_pct >= 90 else (YELLOW if hit_pct >= 50 else RED)
    hit_text = f"{hit_color}{hit_pct}%{RESET}"
cache_text = "–" if cache_r is None else f"{cache_r}/{cache_w}"

spend_info = ""
if spend is not None:
    prompt_spend  = float(spend.get("prompt_spend") or 0)
    session_spend = float(spend.get("session_spend") or 0)
    agent_count   = int(spend.get("agent_count") or 0)
    agents_spend  = float(spend.get("agents_spend") or 0)
    cost_color = RED if prompt_spend >= 0.50 else (YELLOW if prompt_spend >= 0.10 else GREEN)
    spend_info = (
        f" {cost_color}prompt{RESET} {WHITE}${prompt_spend:.2f}{RESET}"
        f" {CYAN}session{RESET} {WHITE}${session_spend:.2f}{RESET}"
    )
    if agent_count:
        noun = "agent" if agent_count == 1 else "agents"
        spend_info += f" (including {WHITE}{agent_count}{RESET} {noun} {WHITE}${agents_spend:.2f}{RESET})"

compact_info = ""
compact_file = Path.home() / ".claude/compaction/result.json"
if compact_file.exists():
    try:
        c = json.loads(compact_file.read_text())
        if c.get("session_id") == session_id:
            reduced = c.get("reduced", 0)
            before  = c.get("tokens_before", 0)
            pct     = int(reduced * 100 / before) if before else 0
            compact_info = (
                f" {YELLOW}compact{RESET}:{WHITE}-{reduced}tok(-{pct}%){RESET}"
            )
    except Exception:
        pass

sid = session_id if session_id else "?"

def fmt_tok(n):
    if n >= 1_000_000:
        v = n / 1_000_000
        return f"{v:.0f}M" if v == int(v) else f"{v:.1f}M"
    if n >= 1_000:
        v = n / 1_000
        return f"{v:.0f}K" if v == int(v) else f"{v:.1f}K"
    return str(n)

sys.stdout.write(
    f"{BOLD}{CYAN}[{model}]{RESET} "
    f"{GREEN}sid{RESET}:{WHITE}{sid}{RESET} "
    f"{BLUE}in{RESET}:{WHITE}{in_tok}{RESET}({WHITE}{total_in}{RESET}) "
    f"{MAGENTA}out{RESET}:{WHITE}{out_tok}{RESET} "
    f"{CYAN}cache(r/w){RESET}:{WHITE}{cache_text}{RESET} "
    f"{CYAN}hit{RESET}:{hit_text} "
    f"{ctx_color}ctx{RESET}:{WHITE}{ctx_pct}%{RESET}({WHITE}{fmt_tok(total_in)}{RESET})"
    f"{spend_info}"
    f"{compact_info}\n"
)

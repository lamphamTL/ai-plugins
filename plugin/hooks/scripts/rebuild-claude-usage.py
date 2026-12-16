#!/usr/bin/env python3
"""One-off: recompute ~/.claude/token-usage/usage.jsonl from transcripts.

Earlier hook versions counted every transcript line's usage, but Claude Code
repeats one API message's usage on each content-block line, roughly doubling
tokens and cost. This rebuilds entries whose transcripts still exist.

Usage: rebuild-claude-usage.py [--dry-run]
"""
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hosts.claude.model_pricing import USAGE_JSONL  # noqa: E402
from hosts.claude.rebuild_usage import rebuild  # noqa: E402

dry_run = "--dry-run" in sys.argv[1:]
if not USAGE_JSONL.exists():
    sys.exit(f"No usage log at {USAGE_JSONL}")

entries = [json.loads(l) for l in USAGE_JSONL.read_text(encoding="utf-8").splitlines() if l.strip()]
summary = rebuild(entries)
ratio = summary["old_usd"] / summary["new_usd"] if summary["new_usd"] else float("nan")
print(f"rebuilt {summary['rebuilt']} entries, kept {summary['kept']} (no transcript)")
print(f"total ${summary['old_usd']:.2f} -> ${summary['new_usd']:.2f} ({ratio:.2f}x lower)")

if dry_run:
    print("dry run: nothing written")
    sys.exit(0)

backup = USAGE_JSONL.with_name(f"{USAGE_JSONL.name}.bak-{datetime.now():%Y%m%d-%H%M%S}")
shutil.copy2(USAGE_JSONL, backup)
tmp = USAGE_JSONL.with_suffix(".jsonl.tmp")
tmp.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
tmp.replace(USAGE_JSONL)
print(f"written; backup at {backup}")
